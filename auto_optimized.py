#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AnyRouter 自动签到（纯 API 版）

适配 2026-12 之后的 anyrouter.top：
  1. 全站挂在阿里云 ESA 后面，未通过 `acw_sc__v2` 挑战的请求会被返回一段混淆 JS，
     而不是 JSON。这里直接在 Python 里算出这个 cookie，无需浏览器。
  2. 登录接口返回 JWT：POST /api/user/login -> {data: {access_token, user}}
     之后所有请求用 `Authorization: Bearer <token>`，不再依赖会话 cookie。
  3. 签到接口：GET /api/user/checkin 查状态，POST /api/user/checkin 执行签到。

用法:
    python auto_optimized.py            # 读取 anyrouter-accounts.txt 并签到
    python auto_optimized.py --dry-run  # 只查询状态，不真正签到
"""

import html
import os
import random
import re
import sys
import time
from datetime import datetime

import requests

BASE_URL = os.environ.get('ANYROUTER_BASE_URL', 'https://anyrouter.top').rstrip('/')
ACCOUNTS_FILE = os.environ.get('ANYROUTER_ACCOUNTS_FILE', 'anyrouter-accounts.txt')
TIMEOUT = int(os.environ.get('ANYROUTER_TIMEOUT', '30'))
DEFAULT_QUOTA_PER_UNIT = 500000

USER_AGENT = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
    '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
)

# ---------------------------------------------------------------- WAF 挑战 --

# acw_sc__v2 的字符置换表和异或掩码，取自站点下发的挑战脚本
_ACW_POS = [
    0x0f, 0x23, 0x1d, 0x18, 0x21, 0x10, 0x01, 0x26, 0x0a, 0x09,
    0x13, 0x1f, 0x28, 0x1b, 0x16, 0x17, 0x19, 0x0d, 0x06, 0x0b,
    0x27, 0x12, 0x14, 0x08, 0x0e, 0x15, 0x20, 0x1a, 0x02, 0x1e,
    0x07, 0x04, 0x11, 0x05, 0x03, 0x1c, 0x22, 0x25, 0x0c, 0x24,
]
_ACW_MASK = '3000176000856006061501533003690027800375'
_ARG1_RE = re.compile(r"arg1\s*=\s*'([0-9A-Fa-f]+)'")


def acw_sc_v2(arg1):
    """按站点挑战脚本的算法算出 acw_sc__v2 cookie 值"""
    permuted = ''.join(arg1[i - 1] for i in _ACW_POS if i <= len(arg1))
    out = []
    for i in range(0, min(len(permuted), len(_ACW_MASK)), 2):
        out.append('%02x' % (int(permuted[i:i + 2], 16) ^ int(_ACW_MASK[i:i + 2], 16)))
    return ''.join(out)


def extract_arg1(text):
    m = _ARG1_RE.search(text or '')
    return m.group(1) if m else None


# ------------------------------------------------------------------ 客户端 --

class AnyRouterError(Exception):
    pass


class AnyRouterClient:
    def __init__(self, base_url=BASE_URL):
        self.base_url = base_url.rstrip('/')
        self.session = requests.Session()
        self.session.headers.update({
            'User-Agent': USER_AGENT,
            'Accept': 'application/json, text/plain, */*',
            'Accept-Language': 'zh-CN,zh;q=0.9',
        })
        self.token = None
        self.user = None
        self.quota_per_unit = DEFAULT_QUOTA_PER_UNIT

    # -- 底层请求 ---------------------------------------------------------

    def _http(self, method, path, **kwargs):
        url = self.base_url + path
        kwargs.setdefault('timeout', TIMEOUT)
        kwargs.setdefault('allow_redirects', True)
        if self.token:
            self.session.headers['Authorization'] = 'Bearer ' + self.token
        return self.session.request(method, url, **kwargs)

    def request(self, method, path, **kwargs):
        """发请求；遇到 WAF 挑战页就先解掉再重试"""
        for attempt in range(4):
            resp = self._http(method, path, **kwargs)
            arg1 = extract_arg1(resp.text)
            if arg1 is None:
                return resp
            cookie = acw_sc_v2(arg1)
            self.session.cookies.set('acw_sc__v2', cookie, domain=self._cookie_domain())
            print('    [waf] 已通过 JS 挑战 (第 %d 次)' % (attempt + 1))
        return resp

    def _cookie_domain(self):
        host = self.base_url.split('://', 1)[-1].split('/')[0]
        return host

    def api(self, method, path, **kwargs):
        """调用 API 并返回 (data, message)；非 2xx 或 success=false 抛错"""
        resp = self.request(method, path, **kwargs)
        try:
            payload = resp.json()
        except ValueError:
            snippet = (resp.text or '')[:160].replace('\n', ' ')
            raise AnyRouterError('接口返回非 JSON (HTTP %s): %s' % (resp.status_code, snippet))

        if resp.status_code >= 400 or payload.get('success') is False:
            msg = payload.get('message') or payload.get('error') or ('HTTP %s' % resp.status_code)
            raise AnyRouterError(str(msg))
        return payload.get('data'), payload.get('message') or ''

    # -- 业务接口 ---------------------------------------------------------

    def load_status(self):
        data, _ = self.api('GET', '/api/status')
        self.quota_per_unit = data.get('quota_per_unit') or DEFAULT_QUOTA_PER_UNIT
        return data

    def login(self, username, password):
        data, _ = self.api('POST', '/api/user/login',
                           json={'username': username, 'password': password})
        self.token = data.get('access_token') or data.get('token')
        self.user = data.get('user') or {}
        if not self.token:
            raise AnyRouterError('登录响应里没有 access_token')
        self.session.headers['Authorization'] = 'Bearer ' + self.token
        return self.user

    def get_self(self):
        data, _ = self.api('GET', '/api/user/self')
        return data or {}

    def checkin_status(self):
        data, _ = self.api('GET', '/api/user/checkin')
        return data or {}

    def do_checkin(self):
        data, message = self.api('POST', '/api/user/checkin')
        return data or {}, message

    # -- 金额换算 ---------------------------------------------------------

    def to_usd(self, quota):
        try:
            return float(quota) / float(self.quota_per_unit or DEFAULT_QUOTA_PER_UNIT)
        except (TypeError, ValueError, ZeroDivisionError):
            return 0.0


# ------------------------------------------------------------------- 账号 --

def load_accounts(filename=ACCOUNTS_FILE):
    """从文件加载账号列表，每行 `用户名,密码`，# 开头为注释"""
    accounts = []
    if not os.path.exists(filename):
        print('错误: 账号文件 %s 不存在！' % filename)
        return accounts

    with open(filename, 'r', encoding='utf-8-sig') as f:
        for line_num, line in enumerate(f, 1):
            line = line.strip()
            if not line or line.startswith('#'):
                continue
            if ',' not in line:
                print('警告: 第 %d 行缺少逗号分隔符，已跳过' % line_num)
                continue
            username, password = (part.strip() for part in line.split(',', 1))
            if not username or not password:
                print('警告: 第 %d 行格式不正确，已跳过' % line_num)
                continue
            accounts.append({'username': username, 'password': password})

    print('成功加载 %d 个账号' % len(accounts))
    return accounts


# ------------------------------------------------------------------ 单账号 --

def run_account(account, dry_run=False):
    username = account['username']
    print('[*] 正在处理账号: %s' % username)
    client = AnyRouterClient()

    try:
        client.load_status()
        user = client.login(username, password=account['password'])
        print('    [+] 登录成功: %s (id=%s)' % (user.get('display_name') or user.get('username') or '-',
                                                user.get('id', '-')))

        status = client.checkin_status()
        if not status.get('enabled'):
            return {'success': False, 'message': '站点未开启签到', 'balance_info': None}

        stats = status.get('stats') or {}
        note = ''
        if stats.get('checked_in_today'):
            note = '今日已签到'
            print('    [=] %s（累计 %s 次）' % (note, stats.get('total_checkins', '-')))
        elif dry_run:
            note = '今日未签到（dry-run 未执行）'
            print('    [=] %s' % note)
        else:
            data, message = client.do_checkin()
            awarded = data.get('quota_awarded', 0)
            note = '%s +$%.2f' % (message or '签到成功', client.to_usd(awarded))
            print('    [+] %s' % note)

        self_info = client.get_self()
        balance_parts = []
        if self_info:
            quota = self_info.get('quota', 0)
            used = self_info.get('used_quota', 0)
            balance_parts.append('💰 当前余额: $%.2f' % client.to_usd(quota))
            balance_parts.append('📊 历史消耗: $%.2f' % client.to_usd(used))
            if self_info.get('request_count') is not None:
                balance_parts.append('🔢 请求次数: %s' % self_info['request_count'])
            if self_info.get('display_name'):
                balance_parts.append('👤 用户: %s' % self_info['display_name'])
        if stats.get('total_checkins') is not None:
            balance_parts.append('📅 累计签到: %s 次' % stats['total_checkins'])
        balance_info = ' | '.join(balance_parts) if balance_parts else None

        return {'success': True, 'message': note, 'balance_info': balance_info}

    except AnyRouterError as exc:
        print('    [!] 失败: %s' % exc)
        return {'success': False, 'message': str(exc), 'balance_info': None}
    except requests.RequestException as exc:
        print('    [!] 网络错误: %s' % exc)
        return {'success': False, 'message': '网络错误: %s' % exc, 'balance_info': None}
    except Exception as exc:  # noqa: BLE001 - 单账号失败不应中断整批
        print('    [!] 异常: %s' % exc)
        return {'success': False, 'message': '%s: %s' % (type(exc).__name__, exc), 'balance_info': None}


# -------------------------------------------------------------------- 主流程 --

def main(send_notification=True, dry_run=False):
    print('=' * 70)
    print('AnyRouter 自动签到 (API 版)  %s' % datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
    print('=' * 70)

    accounts = load_accounts()
    if not accounts:
        print('没有可处理的账号，退出。')
        return []

    results = []
    start = time.time()

    for index, account in enumerate(accounts):
        print('\n📋 处理账号 %d/%d: %s' % (index + 1, len(accounts), account['username']))
        t0 = time.time()
        outcome = run_account(account, dry_run=dry_run)
        duration = time.time() - t0
        results.append({
            'username': account['username'],
            'success': outcome['success'],
            'duration': duration,
            'balance_info': outcome['balance_info'],
            'message': outcome['message'],
            'error': '' if outcome['success'] else outcome['message'],
        })
        print('    %s (耗时 %.1fs)' % ('✅ 成功' if outcome['success'] else '❌ 失败', duration))

        if index < len(accounts) - 1:
            delay = random.randint(1, 3)
            print('⏰ 等待 %d 秒后处理下一个账号...' % delay)
            time.sleep(delay)

    total_time = time.time() - start
    success_count = sum(1 for r in results if r['success'])

    print('\n' + '=' * 70)
    print('📊 处理结果统计')
    print('=' * 70)
    print('✅ 成功: %d/%d' % (success_count, len(results)))
    print('❌ 失败: %d/%d' % (len(results) - success_count, len(results)))
    print('⏱️  总耗时: %.1f 秒' % total_time)

    print('\n💰 账号概览:')
    print('-' * 70)
    for result in results:
        short = result['username'].split('@')[0]
        status = '✅ 签到成功' if result['success'] else '❌ 签到失败'
        print('📧 %-20s | %s | ⏱️ %.1fs' % (short, status, result['duration']))
        if result.get('balance_info'):
            print('   %s' % result['balance_info'])
        if result.get('message'):
            print('   📝 %s' % result['message'])
    print('=' * 70)

    if send_notification:
        try:
            from telegram_notify import TelegramNotifier
            notifier = TelegramNotifier()
            if notifier.is_configured():
                payload = []
                for result in results:
                    payload.append({
                        'account': result['username'],
                        'success': result['success'],
                        'status': '签到成功' if result['success'] else '签到失败',
                        'balance_info': result.get('balance_info') or '',
                        'message': html.escape((result.get('message') or '')[:160]),
                    })
                notifier.send_anyrouter_result(payload)
        except Exception as exc:  # noqa: BLE001 - 通知失败不影响结果
            print('发送 Telegram 通知失败: %s' % exc)

    return results


if __name__ == '__main__':
    main(dry_run='--dry-run' in sys.argv)
