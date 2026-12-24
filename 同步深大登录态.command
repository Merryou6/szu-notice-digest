#!/usr/bin/env bash
set -euo pipefail

REMOTE_HOST="${GWT_REMOTE_HOST:-aliyun-1}"
REMOTE_DIR="${GWT_REMOTE_DIR:-/root/gongwentong}"
REMOTE_ENV="${REMOTE_DIR}/.env"
REMOTE_LOCK="/root/.local/state/gongwentong/locks/keepalive-dead.lock"
NO_PAUSE=0
if [[ "${1:-}" == "--no-pause" ]]; then
  NO_PAUSE=1
fi

on_exit() {
  local rc=$?
  if [[ "$rc" -ne 0 ]]; then
    echo ""
    echo "❌ 同步未完成（退出码 $rc）"
  fi
  if [[ "$NO_PAUSE" -eq 0 && -t 0 ]]; then
    echo ""
    read -r -p "按回车键关闭窗口..." _
  fi
  exit "$rc"
}
trap on_exit EXIT

echo "=== 同步深大登录态 → ${REMOTE_HOST} ==="
echo ""
echo "在浏览器打开并登录：https://authserver.szu.edu.cn/authserver/login"
echo "打开 DevTools → Application → Cookies → https://authserver.szu.edu.cn"
echo "支持粘贴以下任一格式："
echo "  1) 整条 Cookie（如 CASTGC=...; MULTIFACTOR_BROWSER_FINGERPRINT=...）"
echo "  2) 直接粘贴 CASTGC 的值（以 TGT- 开头）"
echo ""

export GWT_REMOTE_HOST="$REMOTE_HOST"
export GWT_REMOTE_ENV="$REMOTE_ENV"
export GWT_REMOTE_LOCK="$REMOTE_LOCK"
export GWT_REMOTE_DIR="$REMOTE_DIR"

read -r -d '' PY_CODE <<'PY' || true
import getpass
import http.cookiejar
import json
import os
import re
import shlex
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

LISTING_URL = os.environ.get("GWT_LISTING_URL", "https://www1.szu.edu.cn/board/infolist.asp")
REMOTE_HOST = os.environ["GWT_REMOTE_HOST"]
REMOTE_ENV = os.environ["GWT_REMOTE_ENV"]
REMOTE_LOCK = os.environ["GWT_REMOTE_LOCK"]
REMOTE_DIR = os.environ["GWT_REMOTE_DIR"]
ALLOWED_HOSTS = {urllib.parse.urlparse(LISTING_URL).netloc.lower(), "authserver.szu.edu.cn"}
LOGIN_TITLE = re.compile(r"<title[^>]*>\s*(?:深圳大学\s*[-—_·]?\s*)?统一身份认证(?:平台|系统)?\s*</title>", re.I)
PASSWORD_INPUT = re.compile(r"""type=["']?password""", re.I)


def read_input_secret() -> str:
    if sys.stdin.isatty():
        raw = getpass.getpass("请粘贴 Cookie 后按回车（输入不会回显）：")
    else:
        raw = sys.stdin.read()
    return raw.strip()


def parse_cookies(raw: str) -> dict[str, str]:
    text = raw.strip()
    if not text:
        return {}
    # 兼容直接粘贴 cURL 命令里的 cookie
    m = re.search(r"""(?:-b|--cookie|-H\s+['"]cookie:\s*)['"]?([^'"]+)""", text, re.I)
    if m and "castgc=" in m.group(1).lower():
        text = m.group(1).strip()
    if text.lower().startswith("cookie:"):
        text = text.split(":", 1)[1].strip()
    # 兼容只粘贴 CASTGC 的裸值（如 TGT-...）
    if "=" not in text and " " not in text and ";" not in text:
        return {"CASTGC": text}
    out: dict[str, str] = {}
    for part in text.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        name, value = part.split("=", 1)
        name, value = name.strip(), value.strip()
        if name and value:
            out[name] = value
    return out


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def verify_and_exchange(cookies_map: dict[str, str]) -> tuple[bool, str, str]:
    jar = http.cookiejar.CookieJar()
    for name, value in cookies_map.items():
        path = "/authserver" if name.upper() == "CASTGC" else "/"
        ck = http.cookiejar.Cookie(
            version=0, name=name, value=value, port=None, port_specified=False,
            domain="authserver.szu.edu.cn", domain_specified=True, domain_initial_dot=False,
            path=path, path_specified=True, secure=True, expires=None, discard=True,
            comment=None, comment_url=None, rest={}, rfc2109=False,
        )
        jar.set_cookie(ck)

    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(jar),
        NoRedirect(),
    )
    opener.addheaders = [("User-Agent", "gongwentong/0.2 (+personal notice digest)")]

    cur = LISTING_URL
    final_url = cur
    final_html = ""
    for _ in range(12):
        req = urllib.request.Request(cur)
        try:
            with opener.open(req, timeout=20) as resp:
                final_url = resp.geturl()
                final_html = resp.read().decode("gb18030", errors="replace")
                break
        except urllib.error.HTTPError as e:
            if e.code in (301, 302, 303, 307, 308):
                loc = e.headers.get("Location")
                if not loc:
                    return False, f"收到重定向 HTTP {e.code} 但无 Location", ""
                nxt = urllib.parse.urljoin(cur, loc)
                nxt_host = urllib.parse.urlparse(nxt).netloc.lower()
                if nxt_host not in ALLOWED_HOSTS:
                    return False, f"CAS 跳转到非预期域名：{nxt_host}", ""
                cur = nxt
                continue
            return False, f"校验请求返回 HTTP {e.code}", ""
        except Exception as exc:
            return False, f"网络校验失败：{exc}", ""
    else:
        return False, "CAS 重定向次数过多", ""

    low_url = final_url.lower()
    head = final_html[:8000]
    if "reauthloginview" in low_url or "reauthcheck" in low_url:
        return False, "统一身份认证要求重新验证（reAuth/多因子），请先在浏览器重新登录再复制", ""
    if "authserver" in low_url or LOGIN_TITLE.search(head) or PASSWORD_INPUT.search(head):
        return False, "未登录或 CASTGC 已过期", ""
    if urllib.parse.urlparse(LISTING_URL).netloc.lower() not in low_url or "view.asp?id=" not in final_html:
        return False, f"校验后未进入公文通列表页（{final_url}）", ""

    asp = [
        f"{c.name}={c.value}"
        for c in jar
        if "szu.edu.cn" in (c.domain or "").lower()
        and c.name.upper().startswith("ASPSESSIONID")
        and c.value
    ]
    if not asp:
        return False, "通过校验但未获得 ASPSESSIONID Cookie", ""
    return True, "", "; ".join(asp)


raw = read_input_secret()
if not raw:
    print("❌ 未输入任何内容，已取消（未修改服务器）。")
    sys.exit(1)

parsed = parse_cookies(raw)
if "CASTGC" not in parsed:
    # 兼容大小写
    match_key = next((k for k in parsed if k.upper() == "CASTGC"), None)
    if match_key:
        parsed["CASTGC"] = parsed.pop(match_key)
    else:
        print("❌ 未识别到 CASTGC Cookie，已取消（未修改服务器）。")
        sys.exit(1)

if any("\n" in k or "\r" in k or "\n" in v or "\r" in v for k, v in parsed.items()):
    print("❌ Cookie 含非法换行符，已取消（未修改服务器）。")
    sys.exit(1)

keep_names = ["CASTGC", "MULTIFACTOR_BROWSER_FINGERPRINT"]
cas_items = {}
for k, v in parsed.items():
    ku = k.upper()
    if ku in keep_names:
        cas_items[ku] = v

print(f"\n1/3 已读取：{', '.join(cas_items.keys())}（CASTGC 长度 {len(cas_items['CASTGC'])}）")
print("2/3 正在校验该登录态是否有效...")

ok, err, board_cookie = verify_and_exchange(cas_items)
if not ok:
    print(f"❌ 校验失败：{err}")
    print("   未修改服务器上的 .env。")
    sys.exit(1)

cas_header = "; ".join(f"{k}={v}" for k, v in cas_items.items())
print("   ✓ 校验通过，已成功换取公文通 ASPSESSIONID")
print(f"3/3 正在通过 SSH 同步到 {REMOTE_HOST}:{REMOTE_ENV} ...")

remote_code = (
    "import json, os, re, sys\n"
    "from pathlib import Path\n"
    "d = json.load(sys.stdin)\n"
    "cas = str(d.get('cas_cookie') or '').strip()\n"
    "board = str(d.get('board_cookie') or '').strip()\n"
    "if not cas or not board or '\\n' in cas or '\\r' in cas or '\\n' in board or '\\r' in board:\n"
    "    raise SystemExit('INVALID COOKIE PAYLOAD')\n"
    "env_file = Path(sys.argv[1])\n"
    "text = env_file.read_text(encoding='utf-8') if env_file.exists() else ''\n"
    "def upsert(content, key, value):\n"
    "    new_content, n = re.subn(r'^' + re.escape(key) + r'=.*$', lambda _: key + '=' + value, content, count=1, flags=re.M)\n"
    "    if n == 0:\n"
    "        sep = '' if (not content or content.endswith('\\n')) else '\\n'\n"
    "        new_content = content + sep + key + '=' + value + '\\n'\n"
    "    return new_content\n"
    "text = upsert(text, 'GWT_CAS_COOKIE', cas)\n"
    "text = upsert(text, 'GWT_COOKIE', board)\n"
    "tmp = env_file.with_name(env_file.name + '.tmp')\n"
    "tmp.write_text(text, encoding='utf-8')\n"
    "os.chmod(tmp, 0o600)\n"
    "os.replace(tmp, env_file)\n"
    "lock = Path(sys.argv[2])\n"
    "if lock.exists():\n"
    "    lock.unlink()\n"
    "print('   ✓ 远程 .env 已更新（权限 600），旧暂停锁已清除')\n"
)

payload = json.dumps({"cas_cookie": cas_header, "board_cookie": board_cookie})
remote_cmd = " ".join(shlex.quote(a) for a in ["python3", "-c", remote_code, REMOTE_ENV, REMOTE_LOCK])
res = subprocess.run(
    ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", REMOTE_HOST, remote_cmd],
    input=payload,
    text=True,
    check=False,
)
if res.returncode != 0:
    print("❌ SSH 写入服务器失败。")
    sys.exit(res.returncode)

subprocess.run(
    ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", REMOTE_HOST,
     f"cd '{REMOTE_DIR}' && '{REMOTE_DIR}/.venv/bin/python' '{REMOTE_DIR}/gongwentong.py' check && '{REMOTE_DIR}/.venv/bin/python' '{REMOTE_DIR}/gongwentong.py' keepalive"],
    check=True,
)
print("\n✅ 同步成功！接下来 CASTGC 有效期内服务器会自己续期，不依赖 Mac。")
PY
/usr/bin/python3 -c "$PY_CODE"
