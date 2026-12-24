import json
import smtplib
from pathlib import Path

import httpx
import pytest

import gongwentong as g


def _row(i: int, day: str = "2026-12-10", unit: str = "教务部", title: str = "期末考试通知", att: bool = False) -> str:
    ac = '<img src="../images/attach.gif">' if att else ""
    return (
        f'<tr><td>{i}</td><td><a href="?infotype=教务">教务</a></td>'
        f'<td><a href=# onclick="from_username.value=\'{unit}\'">{unit}</a></td>'
        f'<td><a href="view.asp?id=5900{i:02d}">{title}</a></td><td>{ac}</td><td>{day}</td></tr>'
    )


def _listing(rows: list[str], total: int | None = None) -> str:
    echo = f"1周内｜关键字“无”｜共{total}条" if total is not None else ""
    return f"<html><body><div>{echo}</div><table>{''.join(rows)}</table></body></html>"


def test_parse_listing_and_self_check():
    items, echo, acc = g.parse_listing(_listing([_row(1), _row(2)], total=2), g.LISTING_URL)
    assert len(items) == 2 and echo == 2 and acc == 2
    with pytest.raises(g.SiteMismatch):
        g.parse_listing(_listing([_row(1)], total=5), g.LISTING_URL)


def test_sso_maintenance_notice_is_not_login_page():
    html = "<html><head><title>关于统一身份认证平台紧急维护的通知—深圳大学内部网</title></head><body><div>正文</div></body></html>"
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, content=html.encode("gb18030"))))
    st, _, raw, _ = g._get(client, g.LISTING_URL, "www1.szu.edu.cn")
    assert st == 200 and "紧急维护" in raw.decode("utf-8")


def test_parse_article_extracts_images_and_strips_identity():
    html = (
        '<html><body><a href="https://authserver.szu.edu.cn/personalInfo" title="王小二（2099123456）">王小二</a>'
        '<div>（王小二2099123456 2026-12-10 10:00:00浏览）正文内容' + "说明。" * 50 +
        '<img src="../images/attach.gif"><img src="../upload/poster.png">'
        '<a href="../upload/file.xlsx">附件</a></div></body></html>'
    )
    art = g.parse_article(html, "https://www1.szu.edu.cn/board/view.asp?id=590001")
    assert "王小二" not in art["text"] and "2099123456" not in art["text"]
    assert art["images"] == ["https://www1.szu.edu.cn/upload/poster.png"]
    assert art["attachments"] == ["https://www1.szu.edu.cn/upload/file.xlsx"]


def test_parse_json_and_multimodal_400_fallback(monkeypatch):
    assert g._parse_json('[1] 结果：{"selected_urls": [], "general_summary": "详见[通知]"} [完]')["selected_urls"] == []
    seen = []

    def fake_post(url, headers=None, json=None, timeout=None):
        seen.append(json)
        req = httpx.Request("POST", url)
        if len(seen) == 1:
            return httpx.Response(400, request=req)
        return httpx.Response(200, request=req, json={"choices": [{"message": {"content": '{"items": [{"url": "u", "summary": "ok"}]}'}}]})

    monkeypatch.setattr(httpx, "post", fake_post)
    cfg = g.Cfg(llm_base="https://api.example.com", llm_key="k", llm_model="m", send_to_llm=True)
    out = g._chat(cfg, "hi", ["data:image/png;base64,AAAA"])
    assert out["items"][0]["summary"] == "ok"
    assert isinstance(seen[0]["messages"][0]["content"], list)
    assert isinstance(seen[1]["messages"][0]["content"], str)


def test_send_mail_html_and_ssl_465(monkeypatch):
    sent = []

    class FakeSSL:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def login(self, *a): pass
        def send_message(self, msg): sent.append(msg)

    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSSL)
    cfg = g.Cfg(smtp_host="smtp.qq.com", smtp_port=465, smtp_user="u", smtp_pass="p", smtp_to="a@b.c")
    g.send_mail(cfg, "公文通日报", "# 标题\n\n## ⏰ 近期截止\n- **12月15日** — <script>x</script>\n    https://example.com/1\n")
    html = sent[0].get_body(preferencelist=("html",)).get_content()
    assert "<script>" not in html and "&lt;script&gt;" in html and 'href="https://example.com/1"' in html


def test_keepalive_alert_once(tmp_path, monkeypatch):
    calls, alerts = [], []
    monkeypatch.setattr(g, "_get", lambda *a, **k: (calls.append(1), (_ for _ in ()).throw(g.SessionExpired("302"))))
    monkeypatch.setattr(g, "send_mail", lambda *a, **k: alerts.append(a[1]) or "smtp")
    cfg = g.Cfg(cookie="ASPSESSIONIDA=old", state_dir=tmp_path)
    g.run_keepalive(cfg, alert_once=True)
    g.run_keepalive(cfg, alert_once=True)
    assert len(calls) == 1 and len(alerts) == 1
    cfg2 = g.Cfg(cookie="ASPSESSIONIDA=new", state_dir=tmp_path)
    g.run_keepalive(cfg2, alert_once=True)
    assert len(calls) == 2 and len(alerts) == 2


def test_keepalive_cas_auto_refresh_no_alert(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("GWT_COOKIE=ASPSESSIONIDOLD=111\nGWT_CAS_COOKIE=CASTGC=tgc-ok\n", encoding="utf-8")
    alerts = []

    def fake_get(client, url, host, **kw):
        if "ASPSESSIONIDNEW=222" in (client.headers.get("Cookie") or ""):
            return 200, "text/html", b"<html>ok</html>", url
        raise g.SessionExpired("302 -> caslogin")

    class FakeCasClient:
        def __init__(self, cookies=None, headers=None, timeout=None, follow_redirects=False):
            self.cookies = cookies or httpx.Cookies()
            self.step = 0

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url):
            self.step += 1
            req = httpx.Request("GET", url)
            if self.step == 1:
                return httpx.Response(302, request=req, headers={"location": "/manage/caslogin.asp?rurl=%2Fboard%2F"})
            if self.step == 2:
                return httpx.Response(302, request=req, headers={"location": "https://authserver.szu.edu.cn/authserver/login?service=x"})
            if self.step == 3:
                assert any(c.name == "CASTGC" and c.value == "tgc-ok" for c in self.cookies.jar)
                return httpx.Response(302, request=req, headers={"location": "https://www1.szu.edu.cn/board/infolist.asp"})
            self.cookies.set("ASPSESSIONIDNEW", "222", domain="www1.szu.edu.cn", path="/")
            return httpx.Response(200, request=req, content='<a href="view.asp?id=590001">t</a>'.encode("gb18030"))

    orig_client = httpx.Client
    monkeypatch.setattr(g, "_get", fake_get)
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: FakeCasClient(*a, **k) if "cookies" in k else orig_client(*a, **k))
    monkeypatch.setattr(g, "send_mail", lambda *a, **k: alerts.append(a) or "smtp")

    cfg = g.Cfg(
        cookie="ASPSESSIONIDOLD=111",
        cas_cookie="CASTGC=tgc-ok; MULTIFACTOR_BROWSER_FINGERPRINT=fp",
        state_dir=tmp_path,
        env_file=env_file,
    )
    g.run_keepalive(cfg, alert_once=True)
    assert alerts == []
    assert cfg.cookie == "ASPSESSIONIDNEW=222"
    assert "GWT_COOKIE=ASPSESSIONIDNEW=222" in env_file.read_text(encoding="utf-8")
    assert not (tmp_path / "locks" / "keepalive-dead.lock").exists()


def test_keepalive_cas_reauth_alerts_once_then_recovers_on_new_cas(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("GWT_COOKIE=ASPSESSIONIDOLD=111\nGWT_CAS_COOKIE=CASTGC=tgc-dead\n", encoding="utf-8")
    alerts = []

    def fake_get(client, url, host, **kw):
        raise g.SessionExpired("302 -> caslogin")

    def fake_refresh(cfg):
        if "tgc-fresh" in cfg.cas_cookie:
            cfg.cookie = "ASPSESSIONIDNEW=333"
            return True, "ok"
        return False, "统一身份认证要求重新验证（reAuth/多因子）"

    monkeypatch.setattr(g, "_get", fake_get)
    monkeypatch.setattr(g, "_refresh_cookie_from_cas", fake_refresh)
    monkeypatch.setattr(g, "send_mail", lambda cfg, title, body: alerts.append((title, body)) or "smtp")

    cfg = g.Cfg(cookie="ASPSESSIONIDOLD=111", cas_cookie="CASTGC=tgc-dead", state_dir=tmp_path, env_file=env_file)
    # 1) CAS requires reAuth -> sends 1 alert, creates dead lock
    g.run_keepalive(cfg, alert_once=True)
    assert len(alerts) == 1
    assert "reAuth" in alerts[0][1]
    assert (tmp_path / "locks" / "keepalive-dead.lock").exists()

    # 2) Same stale CAS cookie -> no duplicate alert
    g.run_keepalive(cfg, alert_once=True)
    assert len(alerts) == 1

    # 3) User double-clicks sync script -> new GWT_CAS_COOKIE -> recovers & clears lock
    cfg2 = g.Cfg(cookie="ASPSESSIONIDOLD=111", cas_cookie="CASTGC=tgc-fresh", state_dir=tmp_path, env_file=env_file)
    g.run_keepalive(cfg2, alert_once=True)
    assert len(alerts) == 1
    assert cfg2.cookie == "ASPSESSIONIDNEW=333"
    assert not (tmp_path / "locks" / "keepalive-dead.lock").exists()
