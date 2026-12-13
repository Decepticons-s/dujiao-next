#!/usr/bin/env python3
"""Dujiao-Next 隔离预览：初始化、种子数据和端到端验证。

用法（root，在仓库根目录执行；全部只用标准库）：
  python3 -I deploy/preview/setup.py init      生成状态目录、随机密钥、渲染 config.yml（已存在则保留）
  python3 -I deploy/preview/setup.py up        docker compose up -d（redis + shop + epusdt-sandbox）
  python3 -I deploy/preview/setup.py sandbox   初始化 epusdt 沙箱：管理员、测试商户、黑洞收款地址、沙箱品牌
  python3 -I deploy/preview/setup.py seed      在 dujiao-next 建测试分类、自动发货商品和测试卡密
  python3 -I deploy/preview/setup.py channels  建 epusdt 支付渠道（TRC20 / BEP20）；需超管先在后台手动确认「合规使用声明」
  python3 -I deploy/preview/setup.py gateway-check
                                               按 dujiao-next 的 GMPay 签名直接向沙箱下单，验证协议兼容（不支付）
  python3 -I deploy/preview/setup.py e2e       下单 -> 生成 USDT 支付 -> 伪造回调被拒 -> 模拟链上到账
                                               -> epusdt 发真实签名回调 -> 自动发卡，逐项打印 PASS/FAIL
  python3 -I deploy/preview/setup.py abnormal  异常场景：签名错误、金额不符、重复回调、重复付款、超时未付
  python3 -I deploy/preview/setup.py status    容器、端口和隔离状态
  python3 -I deploy/preview/setup.py down      停止并删除容器（保留状态目录）

约束：
  - 所有密钥只写入 $DJP_STATE/secrets/（0600），脚本不打印任何密钥或口令。
  - 只访问 127.0.0.1:18460 / 18461；从不连接生产网关 pay.great-router.com。
  - 「到账」只在沙箱 epusdt 的 SQLite 里把订单置为已支付，随后由 epusdt 自己的回调
    worker 向 dujiao-next 发送真实的 HMAC-SHA256 签名回调；不涉及任何链上资金。
"""
import base64
import concurrent.futures
import json
import os
import re
import secrets
import sqlite3
import string
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
STATE = os.environ.get("DJP_STATE", "/var/lib/dujiao-shop-preview")
SECRETS = os.path.join(STATE, "secrets")
COMPOSE = ["docker", "compose", "-f", os.path.join(HERE, "docker-compose.yml"), "--project-directory", HERE]

SHOP = "http://127.0.0.1:18460"
GATEWAY = "http://127.0.0.1:18461"
# epusdt 拒绝回环/私网 notify_url，回调走 shop 在 198.18.46.0/24 预览网络上的固定地址（见 docker-compose.yml）
NOTIFY_URL = "http://198.18.46.10:18460/api/v1/payments/callback"
ADMIN_PATH = "/dj-admin-preview"
EP_ADMIN = GATEWAY + "/admin/api/v1"
EP_DB = os.path.join(STATE, "epusdt", "epusdt.db")
SHOP_CONTAINER = "dujiao-preview-shop"

# 沙箱收款地址：公认的黑洞地址（无人持有私钥），只为让 epusdt 能生成订单；预览不收任何真实款项。
SANDBOX_WALLETS = {
    "tron": "T9yD14Nj9j7xAB4dbGeiX9h8unkKHxuWwb",
    "binance": "0x000000000000000000000000000000000000dEaD",
}
# 与主站 New API 的 PayMethods 对应：usdt.tron / usdt.binance
CHANNELS = [
    {"name": "USDT（TRC20）", "network": "tron", "sort": 10},
    {"name": "USDT（BEP20 / BSC）", "network": "binance", "sort": 20},
]
PRODUCT_SLUG = "preview-test-card"
CATEGORY_SLUG = "preview-test"

RESULTS = []


# ---------------------------------------------------------------- helpers
def die(msg):
    sys.exit("ERROR: " + msg)


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok)))
    print(("PASS " if ok else "FAIL ") + name + (" | " + str(detail) if detail else ""))
    return ok


def secret_path(name):
    return os.path.join(SECRETS, name)


def write_private(path, content):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(content)


def load_json(name):
    with open(secret_path(name)) as f:
        return json.load(f)


def save_json(name, obj):
    write_private(secret_path(name), json.dumps(obj, ensure_ascii=False, indent=1) + "\n")


def strong_password(n=20):
    alphabet = string.ascii_letters + string.digits
    while True:
        pw = "".join(secrets.choice(alphabet) for _ in range(n))
        if any(c.islower() for c in pw) and any(c.isupper() for c in pw) and any(c.isdigit() for c in pw):
            return pw


def http(method, url, body=None, headers=None, raw=False, timeout=30):
    data = None
    if body is not None:
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Accept", "application/json")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = resp.read()
            status = resp.status
    except urllib.error.HTTPError as e:
        payload = e.read()
        status = e.code
    if raw:
        return status, payload.decode(errors="replace")
    try:
        return status, json.loads(payload or b"null")
    except ValueError:
        return status, payload.decode(errors="replace")[:300]


def ok_data(status, resp, what):
    if status != 200 or not isinstance(resp, dict) or resp.get("status_code", 0) not in (0, 200):
        die("%s failed: HTTP %s %s" % (what, status, json.dumps(resp, ensure_ascii=False)[:400]))
    return resp.get("data")


def wait_until(fn, timeout, what, interval=2):
    end = time.time() + timeout
    while time.time() < end:
        try:
            v = fn()
            if v:
                return v
        except Exception:  # noqa: BLE001 - polling a service that is still starting
            pass
        time.sleep(interval)
    die("timeout waiting for " + what)


def compose(*args, check_rc=True):
    env = dict(os.environ, DJP_STATE=STATE)
    r = subprocess.run(COMPOSE + list(args), env=env)
    if check_rc and r.returncode != 0:
        die("docker compose %s failed" % " ".join(args))


# ---------------------------------------------------------------- init
def cmd_init():
    if os.geteuid() != 0:
        die("run as root (state dir is root-only)")
    for d in ("", "secrets", "config", "db", "uploads", "logs", "redis", "epusdt"):
        os.makedirs(os.path.join(STATE, d), exist_ok=True)
    os.chmod(STATE, 0o700)
    os.chmod(SECRETS, 0o700)
    os.chown(os.path.join(STATE, "redis"), 999, 1000)  # redis:7-alpine 的 redis 用户

    if not os.path.exists(secret_path("app.json")):
        save_json("app.json", {
            "app_secret_key": secrets.token_hex(32),
            "jwt_secret": secrets.token_hex(32),
            "user_jwt_secret": secrets.token_hex(32),
            "redis_password": secrets.token_hex(24),
        })
        print("generated secrets/app.json")
    app = load_json("app.json")

    if not os.path.exists(secret_path("admin.json")):
        save_json("admin.json", {"username": "admin", "password": strong_password(),
                                 "note": "dujiao-next 预览后台初始管理员，仅首次启动写入数据库"})
        print("generated secrets/admin.json")
    admin = load_json("admin.json")
    write_private(secret_path("admin.env"), "DJ_DEFAULT_ADMIN_USERNAME=%s\nDJ_DEFAULT_ADMIN_PASSWORD=%s\n"
                  % (admin["username"], admin["password"]))
    write_private(secret_path("redis.env"), "REDIS_PASSWORD=%s\n" % app["redis_password"])

    if not os.path.exists(secret_path("guest-test.json")):
        save_json("guest-test.json", {"email": "preview-buyer@example.com", "order_password": strong_password(12)})

    with open(os.path.join(HERE, "config.yml.tmpl")) as f:
        tmpl = f.read()
    rendered = (tmpl.replace("__APP_SECRET_KEY__", app["app_secret_key"])
                .replace("__JWT_SECRET__", app["jwt_secret"])
                .replace("__USER_JWT_SECRET__", app["user_jwt_secret"])
                .replace("__REDIS_PASSWORD__", app["redis_password"]))
    if "__" in "".join(line.split("#")[0] for line in rendered.splitlines()):
        die("unrendered placeholder left in config")
    write_private(os.path.join(STATE, "config", "config.yml"), rendered)
    print("rendered %s/config/config.yml (0600)" % STATE)


def cmd_up():
    compose("up", "-d", "--wait", "redis", "shop")
    compose("up", "-d", "epusdt-sandbox")
    wait_until(lambda: http("GET", SHOP + "/health")[0] == 200, 120, "shop /health")
    print("shop up: %s  admin: %s%s/" % (SHOP, SHOP, ADMIN_PATH))


def cmd_down():
    compose("down")


# ---------------------------------------------------------------- epusdt sandbox
def in_shop(*cmd, input_text=None):
    r = subprocess.run(["docker", "exec", "-i", SHOP_CONTAINER] + list(cmd), input=input_text,
                       capture_output=True, text=True)
    return r.returncode, r.stdout


def ep_login():
    creds = load_json("epusdt-admin.json")
    st, r = http("POST", EP_ADMIN + "/auth/login", {"username": creds["username"], "password": creds["password"]})
    if st != 200 or not ((r or {}).get("data") or {}).get("token"):
        die("epusdt admin login failed: HTTP %s %s" % (st, (r or {}).get("message") if isinstance(r, dict) else r))
    return r["data"]["token"]


def ep(method, path, body=None, token=None):
    return http(method, EP_ADMIN + path, body, {"Authorization": "Bearer " + token})


def cmd_sandbox():
    env_file = os.path.join(STATE, "epusdt", ".env")
    if not os.path.exists(env_file) or "install=true" in open(env_file).read():
        # 首次安装向导只监听容器内 :8000（与 shop 共用网络命名空间，未映射到宿主机）
        wait_until(lambda: in_shop("wget", "-qO-", "http://127.0.0.1:8000/api/install/defaults")[0] == 0,
                   90, "epusdt install wizard")
        req = {"app_name": "epusdt-sandbox", "app_uri": GATEWAY, "http_bind_addr": "0.0.0.0",
               "http_bind_port": 18461, "runtime_root_path": "/data/runtime", "log_save_path": "/data/logs",
               "order_expiration_time": 15, "order_notice_max_retry": 5}
        rc, out = in_shop("wget", "-qO-", "--header", "Content-Type: application/json",
                          "--post-data", json.dumps(req), "http://127.0.0.1:8000/api/install")
        if rc != 0:
            die("epusdt install request failed")
        resp = json.loads(out)
        if not resp.get("init_password"):
            die("epusdt install returned no init password (already installed?)")
        save_json("epusdt-admin.json", {"username": "admin", "password": resp["init_password"],
                                        "note": "epusdt 沙箱管理员，仅预览用"})
        print("epusdt sandbox installed; admin credentials saved to secrets/epusdt-admin.json")
    wait_until(lambda: http("GET", GATEWAY + "/payments/gmpay/v1/config")[0] == 200, 90, "epusdt sandbox API")

    tok = ep_login()
    try:
        # 1) 测试商户（pid + secret_key）
        if not os.path.exists(secret_path("epusdt-merchant.json")):
            st, r = ep("POST", "/api-keys", {"name": "dujiao-preview", "ip_whitelist": "",
                                              "notify_url": NOTIFY_URL}, tok)
            key = ok_data(st, r, "create api key")
            st, r = ep("GET", "/api-keys/%s/secret" % key["id"], None, tok)
            sec = ok_data(st, r, "read api key secret")
            secret_key = sec.get("secret_key") if isinstance(sec, dict) else sec
            if not secret_key:
                die("api key secret missing in response")
            save_json("epusdt-merchant.json", {"id": key["id"], "pid": str(key["pid"]), "secret_key": secret_key})
            print("sandbox merchant created (pid=%s); secret saved to secrets/epusdt-merchant.json" % key["pid"])
        st, r = ep("PATCH", "/api-keys/%s" % load_json("epusdt-merchant.json")["id"], {"notify_url": NOTIFY_URL}, tok)
        ok_data(st, r, "set merchant default notify_url")

        # 2) 黑洞收款地址
        st, r = ep("GET", "/wallets?page=1&page_size=100", None, tok)
        data = ok_data(st, r, "list wallets")
        rows = data.get("list") if isinstance(data, dict) else data
        have = {(w.get("network"), str(w.get("address")).lower()) for w in (rows or [])}
        for net, addr in SANDBOX_WALLETS.items():
            if (net, addr.lower()) not in have:
                st, r = ep("POST", "/wallets", {"network": net, "address": addr, "remark": "SANDBOX 黑洞地址，勿转账"}, tok)
                ok_data(st, r, "add %s wallet" % net)
                print("sandbox wallet added: %s" % net)

        # 3) 收银台标明是沙箱；汇率固定模式（不联网），沿用默认 CNY->USDT 固定汇率
        st, r = ep("PUT", "/settings", {"items": [
            {"group": "brand", "key": "brand.cashier_name", "value": "预览沙箱 · 不收款", "type": "string"},
            {"group": "brand", "key": "brand.site_title", "value": "Dujiao 预览 USDT 沙箱", "type": "string"},
            {"group": "rate", "key": "rate.mode", "value": "fixed", "type": "string"},
        ]}, tok)
        if st != 200:
            print("WARN settings update: HTTP %s %s" % (st, json.dumps(r, ensure_ascii=False)[:300]))
    finally:
        ep("POST", "/auth/logout", {}, tok)

    st, r = http("GET", GATEWAY + "/payments/gmpay/v1/config")
    assets = (r.get("data") or {}).get("supported_assets") or []
    print("sandbox supported_assets:", json.dumps([(a.get("network"), a.get("tokens")) for a in assets], ensure_ascii=False))


# ---------------------------------------------------------------- dujiao-next seed
def dj_admin_token():
    admin = load_json("admin.json")
    st, r = http("POST", SHOP + "/api/v1/admin/login", {"username": admin["username"], "password": admin["password"]})
    data = ok_data(st, r, "dujiao admin login")
    return data["token"]


def dj(method, path, body=None, token=None):
    return http(method, SHOP + "/api/v1/admin" + path, body, {"Authorization": "Bearer " + token})


def list_items(data):
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for k in ("list", "items", "rows"):
            if isinstance(data.get(k), list):
                return data[k]
    return []


def require_compliance_ack(tok):
    """dujiao-next 要求超级管理员在后台阅读并手动键入「合规使用声明」后才开放支付与财务功能。

    这是运营者本人的法律承诺，脚本只检查状态、不代为确认：
    请超管登录 {SHOP}{ADMIN_PATH}/ ，在弹出的「合规使用声明确认」里阅读并键入确认文字。
    """
    st, r = dj("GET", "/compliance/status", None, tok)
    if not (ok_data(st, r, "compliance status") or {}).get("acknowledged"):
        die("payment features are locked until the super admin acknowledges the compliance declaration "
            "in the admin UI (%s%s/). This script will not sign it on anyone's behalf." % (SHOP, ADMIN_PATH))


def cmd_seed():
    """测试分类、商品和卡密（不受合规声明限制）。"""
    tok = dj_admin_token()

    # 分类
    st, r = dj("GET", "/categories", None, tok)
    cats = [c for c in list_items(ok_data(st, r, "list categories")) if c.get("slug") == CATEGORY_SLUG]
    if cats:
        cat_id = cats[0]["id"]
    else:
        st, r = dj("POST", "/categories", {"slug": CATEGORY_SLUG, "name": {
            "zh-CN": "预览测试", "zh-TW": "預覽測試", "en-US": "Preview Test"}, "sort_order": 1}, tok)
        cat_id = ok_data(st, r, "create category")["id"]

    # 商品：自动发货、游客可买、10 元（CNY 计价，经 epusdt 固定汇率折算成 USDT）；
    # payment_channel_ids 为空表示不限渠道
    st, r = dj("GET", "/products?page=1&page_size=100", None, tok)
    prods = [p for p in list_items(ok_data(st, r, "list products")) if p.get("slug") == PRODUCT_SLUG]
    product_body = {
        "category_id": cat_id, "slug": PRODUCT_SLUG,
        "title": {"zh-CN": "【测试】预览卡密商品", "zh-TW": "【測試】預覽卡密商品", "en-US": "[TEST] Preview card"},
        "description": {"zh-CN": "隔离预览测试商品，不发真实卡密。", "zh-TW": "隔離預覽測試商品，不發真實卡密。",
                        "en-US": "Isolated preview test item. Not a real code."},
        "price_amount": 10, "purchase_type": "guest", "fulfillment_type": "auto",
        "stock_display_mode": "exact", "payment_channel_ids": [], "is_active": True, "sort_order": 1,
        "skus": [{"sku_code": "DEFAULT", "price_amount": 10, "is_active": True}],
    }
    if prods:
        pid = prods[0]["id"]
        st, r = dj("PUT", "/products/%s" % pid, product_body, tok)
        ok_data(st, r, "update product")
    else:
        st, r = dj("POST", "/products", product_body, tok)
        pid = ok_data(st, r, "create product")["id"]
    st, r = dj("GET", "/products/%s" % pid, None, tok)
    prod = ok_data(st, r, "get product")
    skus = prod.get("skus") or []
    sku_id = skus[0]["id"] if skus else 0
    print("product ready: id=%s sku=%s slug=%s" % (pid, sku_id, PRODUCT_SLUG))

    # 测试卡密（明显的假值）
    st, r = dj("GET", "/card-secrets/stats?product_id=%s" % pid, None, tok)
    stats = ok_data(st, r, "card stats") or {}
    available = stats.get("available") or stats.get("available_count") or 0
    if int(available or 0) < 3:
        cards = ["PREVIEW-TEST-%s" % secrets.token_hex(4).upper() for _ in range(5)]
        st, r = dj("POST", "/card-secrets/batch", {"product_id": pid, "sku_id": sku_id, "secrets": cards,
                                                    "batch_no": "preview-" + time.strftime("%Y%m%d%H%M%S"),
                                                    "note": "预览测试卡密"}, tok)
        ok_data(st, r, "add card secrets")
        print("added %d test card secrets" % len(cards))
    seed = load_json("seed.json") if os.path.exists(secret_path("seed.json")) else {}
    seed.update({"product_id": pid, "sku_id": sku_id, "category_id": cat_id})
    save_json("seed.json", seed)


def cmd_channels():
    """epusdt 支付渠道（需要超管先在后台确认合规声明）。"""
    merchant = load_json("epusdt-merchant.json")
    tok = dj_admin_token()
    require_compliance_ack(tok)

    # epusdt 原生 provider，transaction 模式分别固定 TRC20 / BEP20
    st, r = dj("GET", "/payment-channels?page=1&page_size=100", None, tok)
    existing = {c.get("name"): c for c in list_items(ok_data(st, r, "list channels"))}
    channel_ids = []
    for ch in CHANNELS:
        cfg = {"gateway_url": GATEWAY, "pid": merchant["pid"], "secret_key": merchant["secret_key"],
               "order_mode": "transaction", "token": "usdt", "network": ch["network"], "currency": "cny",
               "notify_url": NOTIFY_URL, "return_url": SHOP + "/pay"}
        body = {"name": ch["name"], "provider_type": "epusdt", "channel_type": "usdt",
                "interaction_mode": "redirect", "payment_roles": ["guest", "member"], "config_json": cfg,
                "is_active": True, "sort_order": ch["sort"]}
        if ch["name"] in existing:
            cid = existing[ch["name"]]["id"]
            st, r = dj("PUT", "/payment-channels/%s" % cid, body, tok)
            ok_data(st, r, "update channel " + ch["name"])
        else:
            st, r = dj("POST", "/payment-channels", body, tok)
            cid = ok_data(st, r, "create channel " + ch["name"])["id"]
        channel_ids.append(cid)
        print("payment channel ready: id=%s %s (epusdt usdt/%s)" % (cid, ch["name"], ch["network"]))
    seed = load_json("seed.json") if os.path.exists(secret_path("seed.json")) else {}
    seed["channel_ids"] = channel_ids
    save_json("seed.json", seed)


# ---------------------------------------------------------------- gateway protocol check
def gmpay_sign(params, secret_key):
    """与 dujiao-next internal/modules/payment/infrastructure/gateway/epusdt.Sign 相同的算法：
    去掉 signature 与空值，key 升序，k=v 用 & 连接，HMAC-SHA256(secret_key)，小写 hex。"""
    import hashlib
    import hmac

    def fmt(v):
        if isinstance(v, float):
            return str(int(v)) if v.is_integer() else repr(v)
        return str(v)
    keys = sorted(k for k, v in params.items() if k != "signature" and v is not None and str(v).strip() != "")
    content = "&".join("%s=%s" % (k, fmt(params[k])) for k in keys)
    return hmac.new(secret_key.encode(), content.encode(), hashlib.sha256).hexdigest()


def cmd_gateway_check():
    """不经过 dujiao-next，直接按它的 GMPay 签名方式向沙箱下单，验证协议兼容；订单不支付，15 分钟后过期。"""
    merchant = load_json("epusdt-merchant.json")
    order_id = "GWCHK" + time.strftime("%Y%m%d%H%M%S") + secrets.token_hex(3).upper()
    params = {"pid": merchant["pid"], "order_id": order_id, "currency": "cny", "amount": 10.0,
              "notify_url": NOTIFY_URL, "redirect_url": SHOP + "/pay",
              "token": "usdt", "network": "tron", "name": "gateway protocol check"}
    bad = dict(params, order_id=order_id + "X")
    bad["signature"] = gmpay_sign(bad, "wrong-" + secrets.token_hex(8))
    st, r = http("POST", GATEWAY + "/payments/gmpay/v1/order/create-transaction", bad)
    check("sandbox rejects create-transaction with wrong signature",
          not (isinstance(r, dict) and ((r.get("data") or {}).get("trade_id"))),
          "HTTP %s %s" % (st, (r.get("message") if isinstance(r, dict) else str(r))[:60]))

    params["signature"] = gmpay_sign(params, merchant["secret_key"])
    st, r = http("POST", GATEWAY + "/payments/gmpay/v1/order/create-transaction", params)
    data = (r.get("data") or {}) if isinstance(r, dict) else {}
    trade_id = data.get("trade_id") or ""
    check("sandbox accepts dujiao-style HMAC-SHA256 signed order", bool(trade_id),
          "HTTP %s trade_id=%s actual_amount=%s %s" % (st, trade_id, data.get("actual_amount"), data.get("token")))
    if trade_id:
        st, _ = http("GET", GATEWAY + "/pay/checkout-counter/" + trade_id, raw=True)
        check("checkout counter page for the order", st == 200, "HTTP %s url=%s/pay/checkout-counter/%s" % (st, GATEWAY, trade_id))
        tok = ep_login()
        try:
            st, r = ep("GET", "/orders/" + trade_id, None, tok)
            o = ok_data(st, r, "sandbox order")
        finally:
            ep("POST", "/auth/logout", {}, tok)
        check("sandbox order waits on the black-hole TRC20 address, CNY converted at fixed rate",
              o.get("status") == 1 and o.get("receive_address") == SANDBOX_WALLETS["tron"],
              "amount=%s %s -> %s USDT" % (o.get("amount"), o.get("currency"), o.get("actual_amount")))
    print("SUMMARY: %d passed, %d failed" % (sum(1 for _, ok in RESULTS if ok), sum(1 for _, ok in RESULTS if not ok)))
    if any(not ok for _, ok in RESULTS):
        sys.exit(1)


# ---------------------------------------------------------------- e2e
def guest_auth(email, password):
    raw = (email + "\n" + password).encode()
    return {"Authorization": "Guest " + base64.urlsafe_b64encode(raw).decode().rstrip("=")}


def ep_db(query, args=()):
    db = sqlite3.connect(EP_DB, timeout=30)
    try:
        with db:
            cur = db.execute(query, args)
            return cur.fetchall() if query.lstrip().upper().startswith("SELECT") else cur.rowcount
    finally:
        db.close()


def cmd_e2e():
    seed = load_json("seed.json")
    guest = load_json("guest-test.json")
    merchant = load_json("epusdt-merchant.json")
    gh = guest_auth(guest["email"], guest["order_password"])
    channel_id = seed["channel_ids"][0]  # USDT（TRC20）

    st, r = http("GET", SHOP + "/api/v1/public/products/" + PRODUCT_SLUG)
    check("storefront shows test product", st == 200 and isinstance(r, dict) and r.get("data"), "HTTP %s" % st)

    # 1) 下单并发起 USDT 支付
    st, r = http("POST", SHOP + "/api/v1/guest/orders/create-and-pay", {
        "email": guest["email"], "order_password": guest["order_password"],
        "items": [{"product_id": seed["product_id"], "sku_id": seed["sku_id"], "quantity": 1}],
        "channel_id": channel_id})
    data = ok_data(st, r, "guest create-and-pay")
    order = data.get("order") or {}
    order_no = order.get("order_no") or data.get("order_no")
    pay = data.get("payment") or data
    pay_url = data.get("pay_url") or pay.get("pay_url") or pay.get("redirect_url") or ""
    check("order created", bool(order_no), "order_no=%s amount=%s %s" % (order_no, order.get("total_amount"), order.get("currency")))
    if not check("payment created without gateway error", not data.get("payment_error"), data.get("payment_error") or ""):
        sys.exit(1)
    check("payment redirect points at sandbox gateway checkout", pay_url.startswith(GATEWAY + "/pay/checkout-counter/"), pay_url)
    trade_id = pay_url.rstrip("/").rsplit("/", 1)[-1]

    # 2) epusdt 沙箱里的订单
    tok = ep_login()
    try:
        st, r = ep("GET", "/orders/" + trade_id, None, tok)
        o = ok_data(st, r, "sandbox order")
    finally:
        ep("POST", "/auth/logout", {}, tok)
    check("sandbox order: tron/USDT waiting, CNY->USDT converted",
          o.get("network") == "tron" and str(o.get("token")).upper() == "USDT" and o.get("status") == 1,
          "amount=%s %s -> actual=%s USDT, addr=%s" % (o.get("amount"), o.get("currency"), o.get("actual_amount"), o.get("receive_address")))
    check("sandbox order receive address is the black-hole sandbox wallet",
          o.get("receive_address") == SANDBOX_WALLETS["tron"])
    st, html = http("GET", pay_url, raw=True)
    check("checkout counter page served", st == 200, "HTTP %s" % st)

    def guest_order():
        st, r = http("GET", SHOP + "/api/v1/guest/orders/" + order_no, headers=gh)
        return ok_data(st, r, "guest order detail")

    before = guest_order()
    check("before payment: order pending", before.get("status") == "pending_payment", before.get("status"))

    # 3) 伪造 / 篡改回调必须被拒
    cb = {"pid": merchant["pid"], "trade_id": trade_id, "order_id": order_no, "amount": float(o.get("amount")),
          "actual_amount": float(o.get("actual_amount")), "receive_address": o.get("receive_address"),
          "token": "USDT", "block_transaction_id": "FORGED-" + secrets.token_hex(8), "status": 2,
          "signature": secrets.token_hex(32)}
    st, body = http("POST", SHOP + "/api/v1/payments/callback", cb, raw=True)
    check("forged callback (random signature) rejected", body.strip() != "ok", "HTTP %s body=%s" % (st, body.strip()[:40]))
    after_forged = guest_order()
    check("after forged callback: still pending", after_forged.get("status") == "pending_payment", after_forged.get("status"))

    # 4) 模拟链上到账：只改沙箱 epusdt 的订单行，由 epusdt 自己的回调 worker 发签名回调
    n = ep_db("UPDATE orders SET status=2, block_transaction_id=?, callback_confirm=2, callback_num=0, "
              "updated_at=datetime('now','-1 minute') WHERE trade_id=? AND status=1",
              ("SANDBOX-SIMULATED-" + trade_id, trade_id))
    check("sandbox order flipped to paid (simulated chain payment)", n == 1, "rows=%s" % n)

    def callback_acked():
        rows = ep_db("SELECT callback_confirm, callback_num FROM orders WHERE trade_id=?", (trade_id,))
        return rows and rows[0][0] == 1 and rows[0]
    row = wait_until(callback_acked, 90, "epusdt callback ack")
    check("epusdt worker callback acknowledged by dujiao-next", bool(row), "callback_num=%s" % row[1])

    def delivered():
        d = guest_order()
        return d if d.get("status") in ("completed", "delivered") else None
    final = wait_until(delivered, 90, "auto fulfillment")
    content = json.dumps(final, ensure_ascii=False)
    check("order paid and auto-delivered", final.get("status") in ("completed", "delivered"), final.get("status"))
    check("delivered content contains a PREVIEW-TEST card", "PREVIEW-TEST-" in content)

    print("\norder_no=%s trade_id=%s" % (order_no, trade_id))
    print("guest order page: %s/guest/orders (email + order password from secrets/guest-test.json)" % SHOP)
    print("SUMMARY: %d passed, %d failed" % (sum(1 for _, ok in RESULTS if ok), sum(1 for _, ok in RESULTS if not ok)))
    save_json("last-e2e.json", {"order_no": order_no, "trade_id": trade_id, "pay_url": pay_url,
                                "passed": sum(1 for _, ok in RESULTS if ok), "failed": sum(1 for _, ok in RESULTS if not ok)})
    if any(not ok for _, ok in RESULTS):
        sys.exit(1)


# ---------------------------------------------------------------- abnormal cases
APP_LOG = os.path.join(STATE, "logs", "app.log")


def log_mark():
    return os.path.getsize(APP_LOG) if os.path.exists(APP_LOG) else 0


def reject_reasons(mark):
    """mark 之后 dujiao-next 记录的回调拒绝原因（用来确认是因为预期的那一项被拒）。"""
    with open(APP_LOG, "rb") as f:
        f.seek(mark)
        lines = f.read().decode(errors="replace").splitlines()
    out = []
    for line in lines:
        if "callback_handle_failed" in line:
            try:
                out.append(json.loads(line)["error"])
            except (ValueError, KeyError):
                out.append(line[:200])
    return out


def card_stats(tok, product_id):
    st, r = dj("GET", "/card-secrets/stats?product_id=%s" % product_id, None, tok)
    d = ok_data(st, r, "card stats")
    return {k: d.get(k, 0) for k in ("available", "reserved", "used")}


def order_of(tok, order_no):
    st, r = dj("GET", "/orders?page=1&page_size=100", None, tok)
    return next(o for o in list_items(ok_data(st, r, "list orders")) if o.get("order_no") == order_no)


def payments_of(tok, order_no):
    st, r = dj("GET", "/payments?page=1&page_size=100", None, tok)
    rows = [p for p in list_items(ok_data(st, r, "list payments")) if p.get("order_no") == order_no]
    return sorted(rows, key=lambda p: p["id"])


def pay_trade_id(data):
    url = data.get("pay_url") or (data.get("payment") or {}).get("pay_url") or ""
    if not url.startswith(GATEWAY + "/pay/checkout-counter/"):
        die("unexpected pay_url / payment_error: %s %s" % (url, data.get("payment_error")))
    return url.rstrip("/").rsplit("/", 1)[-1]


def place_order(seed, guest, channel_id):
    st, r = http("POST", SHOP + "/api/v1/guest/orders/create-and-pay", {
        "email": guest["email"], "order_password": guest["order_password"],
        "items": [{"product_id": seed["product_id"], "sku_id": seed["sku_id"], "quantity": 1}],
        "channel_id": channel_id})
    data = ok_data(st, r, "guest create-and-pay")
    return (data.get("order") or {}).get("order_no") or data.get("order_no"), pay_trade_id(data)


def sandbox_row(trade_id):
    rows = ep_db("SELECT order_id, amount, actual_amount, receive_address, status, callback_confirm, callback_num "
                 "FROM orders WHERE trade_id=?", (trade_id,))
    keys = ("order_id", "amount", "actual_amount", "receive_address", "status", "callback_confirm", "callback_num")
    return dict(zip(keys, rows[0]))


def signed_callback(merchant, trade_id, **override):
    """按沙箱订单构造回调并用沙箱商户密钥签名；override 在签名前生效（即“签名正确但内容不对”）。"""
    row = sandbox_row(trade_id)
    cb = {"pid": merchant["pid"], "trade_id": trade_id, "order_id": row["order_id"], "amount": float(row["amount"]),
          "actual_amount": float(row["actual_amount"]), "receive_address": row["receive_address"], "token": "USDT",
          "block_transaction_id": "SANDBOX-REPLAY-" + trade_id, "status": 2}
    cb.update(override)
    cb["signature"] = gmpay_sign(cb, merchant["secret_key"])
    return cb


def post_callback(body):
    return http("POST", SHOP + "/api/v1/payments/callback", body, raw=True)[1].strip()


def simulate_paid(trade_id):
    return ep_db("UPDATE orders SET status=2, block_transaction_id=?, callback_confirm=2, callback_num=0, "
                 "updated_at=datetime('now','-1 minute') WHERE trade_id=? AND status=1",
                 ("SANDBOX-SIMULATED-" + trade_id, trade_id))


def set_expire_minutes(tok, minutes):
    st, r = dj("PUT", "/settings", {"key": "order_config", "value": {"payment_expire_minutes": minutes}}, tok)
    ok_data(st, r, "set payment_expire_minutes")


def cmd_abnormal():
    """异常场景：回调签名错误、金额不符、重复回调、重复付款、超时未付。都要求不发卡、不重复发卡。"""
    cmd_seed()  # 卡密不足时补货
    seed = load_json("seed.json")
    guest = load_json("guest-test.json")
    merchant = load_json("epusdt-merchant.json")
    pid = seed["product_id"]
    gh = guest_auth(guest["email"], guest["order_password"])
    tok = dj_admin_token()
    trc20, bep20 = seed["channel_ids"][0], seed["channel_ids"][1]

    def cards_in_guest_view(order_no):
        st, r = http("GET", SHOP + "/api/v1/guest/orders/" + order_no, headers=gh)
        return sorted(set(re.findall(r"PREVIEW-TEST-[0-9A-F]{8}", json.dumps(ok_data(st, r, "guest order")))))

    def untouched(label, order_no, baseline):
        o, now, cards = order_of(tok, order_no), card_stats(tok, pid), cards_in_guest_view(order_no)
        check(label + ": order still pending, no card delivered",
              o["status"] == "pending_payment" and now == baseline and not cards,
              "status=%s cards=%s" % (o["status"], now))

    # ---- 1) 签名错误
    print("\n== 1. bad signature ==")
    order_no, trade_id = place_order(seed, guest, trc20)
    base = card_stats(tok, pid)
    print("order %s reserved stock: %s" % (order_no, base))
    good = signed_callback(merchant, trade_id)
    cases = [
        ("signed with wrong key", dict(good, signature=gmpay_sign(good, "wrong-" + secrets.token_hex(8)))),
        ("random signature", dict(good, signature=secrets.token_hex(32))),
        ("empty signature", dict(good, signature="")),
        ("amount edited after signing", dict(good, amount=0.01)),
        ("status edited after signing", dict(signed_callback(merchant, trade_id, status=1), status=2)),
    ]
    for name, body in cases:
        mark = log_mark()
        resp = post_callback(body)
        why = reject_reasons(mark)
        check("%s -> rejected" % name, resp == "fail" and any("signature" in w for w in why),
              "resp=%s reason=%s" % (resp, why[-1].rsplit(": ", 1)[-1] if why else "?"))
    untouched("after bad signatures", order_no, base)

    # ---- 2) 金额不符 / 状态不是“已支付”（签名本身正确）
    print("\n== 2. amount mismatch (validly signed) ==")
    for name, override, expect in [
        ("amount 9.99 (underpay)", {"amount": 9.99}, "amount mismatch"),
        ("amount 0.01", {"amount": 0.01}, "amount mismatch"),
        ("amount 100 (overpay)", {"amount": 100.0}, "amount mismatch"),
        ("amount 0", {"amount": 0.0}, "amount mismatch"),
        ("status=1 (not paid)", {"status": 1}, "status=1"),
        ("status=3 (expired)", {"status": 3}, "status=3"),
    ]:
        mark = log_mark()
        resp = post_callback(signed_callback(merchant, trade_id, **override))
        why = reject_reasons(mark)
        check("%s -> rejected" % name, resp == "fail" and any(expect in w for w in why),
              "resp=%s reason=%s" % (resp, why[-1].rsplit(": ", 1)[-1] if why else "?"))
    untouched("after mismatched amounts", order_no, base)

    # ---- 3) 重复回调：同一条正确回调并发 20 次（首次到账就撞在一起），完成后再由 epusdt 重发
    print("\n== 3. duplicate callbacks ==")
    body = signed_callback(merchant, trade_id)
    with concurrent.futures.ThreadPoolExecutor(max_workers=20) as pool:
        replies = list(pool.map(post_callback, [body] * 20))
    time.sleep(5)
    after = card_stats(tok, pid)
    first_cards = cards_in_guest_view(order_no)
    check("20 concurrent identical callbacks -> exactly one card delivered",
          after["used"] == base["used"] + 1 and len(first_cards) == 1 and order_of(tok, order_no)["status"] == "completed",
          "replies ok=%d fail=%d cards used %d->%d" % (replies.count("ok"), replies.count("fail"), base["used"], after["used"]))
    for _ in range(3):
        post_callback(body)
    check("3 more replays after completion -> same single card",
          card_stats(tok, pid) == after and cards_in_guest_view(order_no) == first_cards, card_stats(tok, pid))
    # epusdt 自己的“重发回调”：先让沙箱订单变成已支付（它会发一次），再从后台手动重发一次
    simulate_paid(trade_id)
    wait_until(lambda: sandbox_row(trade_id)["callback_confirm"] == 1, 90, "epusdt callback ack")
    etok = ep_login()
    try:
        st, r = ep("POST", "/orders/%s/resend-callback" % trade_id, {}, etok)
    finally:
        ep("POST", "/auth/logout", {}, etok)
    time.sleep(8)
    check("epusdt worker + admin resend-callback -> still one card",
          st == 200 and card_stats(tok, pid) == after and cards_in_guest_view(order_no) == first_cards,
          "resend HTTP %s cards=%s" % (st, card_stats(tok, pid)))
    check("order has exactly one successful payment record",
          [p["status"] for p in payments_of(tok, order_no)] == ["success"])

    # ---- 4) 同一订单付了两次（先选 TRC20，又换 BEP20，两笔都到账）
    print("\n== 4. paid twice (TRC20 and BEP20) ==")
    order_no, t1 = place_order(seed, guest, trc20)
    st, r = http("POST", SHOP + "/api/v1/guest/payments", {"order_no": order_no, "channel_id": bep20}, gh)
    t2 = pay_trade_id(ok_data(st, r, "second payment"))
    base = card_stats(tok, pid)
    r1 = post_callback(signed_callback(merchant, t2))
    time.sleep(5)
    r2 = post_callback(signed_callback(merchant, t1))
    time.sleep(5)
    after = card_stats(tok, pid)
    pays = payments_of(tok, order_no)
    codes = [p.get("exception_code") or "-" for p in pays]
    check("two successful payments -> exactly one card",
          after["used"] == base["used"] + 1 and len(cards_in_guest_view(order_no)) == 1,
          "replies=%s,%s cards used %d->%d" % (r1, r2, base["used"], after["used"]))
    check("the extra payment is flagged for manual refund",
          [p["status"] for p in pays] == ["success", "success"] and sum(c != "-" for c in codes) == 1,
          "exception_code=%s" % codes)

    # ---- 5) 超时未付：临时把付款超时改成 1 分钟，结束后恢复
    print("\n== 5. order timeout ==")
    st, r = dj("GET", "/settings?key=order_config", None, tok)
    original = (ok_data(st, r, "order_config") or {}).get("payment_expire_minutes") or 15
    base = card_stats(tok, pid)
    try:
        set_expire_minutes(tok, 1)
        order_no, trade_id = place_order(seed, guest, trc20)
    finally:
        set_expire_minutes(tok, original)
    check("pending order reserves one card",
          card_stats(tok, pid)["reserved"] == base["reserved"] + 1, card_stats(tok, pid))
    wait_until(lambda: order_of(tok, order_no)["status"] == "canceled", 150, "order timeout cancel", 5)
    check("unpaid order canceled on timeout, reserved card released",
          card_stats(tok, pid) == base and not cards_in_guest_view(order_no), card_stats(tok, pid))
    # 迟到付款：epusdt 订单有效期仍是 15 分钟，此时“链上到账”并回调
    check("late chain payment simulated on gateway", simulate_paid(trade_id) == 1)
    wait_until(lambda: sandbox_row(trade_id)["callback_confirm"] == 1, 90, "late callback ack")
    time.sleep(5)
    pays = payments_of(tok, order_no)
    check("late payment -> order stays canceled, no card",
          order_of(tok, order_no)["status"] == "canceled" and card_stats(tok, pid) == base
          and not cards_in_guest_view(order_no), "status=%s cards=%s" % (order_of(tok, order_no)["status"], card_stats(tok, pid)))
    check("late payment is recorded and flagged for manual handling",
          len(pays) == 1 and pays[0]["status"] == "success" and bool(pays[0].get("exception_code")),
          "status=%s exception_code=%s" % (pays[0]["status"], pays[0].get("exception_code")))

    passed = sum(1 for _, ok in RESULTS if ok)
    print("SUMMARY: %d passed, %d failed" % (passed, len(RESULTS) - passed))
    if passed != len(RESULTS):
        sys.exit(1)


def cmd_status():
    subprocess.run(["docker", "ps", "--filter", "name=dujiao-preview-", "--format",
                    "table {{.Names}}\t{{.Status}}\t{{.Ports}}"])
    print("shop health:", http("GET", SHOP + "/health")[0])
    print("gateway config:", http("GET", GATEWAY + "/payments/gmpay/v1/config")[0])
    rc, _ = in_shop("wget", "-q", "-T", "5", "-O", "/dev/null", "https://pay.great-router.com/")
    print("egress to production gateway from preview:", "BLOCKED" if rc != 0 else "REACHABLE (unexpected!)")


COMMANDS = {"init": cmd_init, "up": cmd_up, "down": cmd_down, "sandbox": cmd_sandbox,
            "seed": cmd_seed, "channels": cmd_channels, "gateway-check": cmd_gateway_check, "e2e": cmd_e2e,
            "abnormal": cmd_abnormal, "status": cmd_status}

if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in COMMANDS:
        sys.exit(__doc__)
    COMMANDS[sys.argv[1]]()
