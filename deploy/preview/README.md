# Dujiao-Next 隔离预览（本机回环，不上线）

按官方「Docker Compose 方案 A：SQLite + Redis」部署 `dujiaonext/dujiao-next:v1.6.1`，另起一个与主站
`great-router-epusdt` **同一镜像摘要**的 epusdt v2 沙箱网关，用来走通 USDT 支付流程。

| 服务 | 地址（仅 127.0.0.1） | 说明 |
| --- | --- | --- |
| 商城前台 | http://127.0.0.1:18460/ | |
| 管理后台 | http://127.0.0.1:18460/dj-admin-preview/ | 账号见 `secrets/admin.json` |
| epusdt 沙箱 | http://127.0.0.1:18461/ | 后台 `/admin`，账号见 `secrets/epusdt-admin.json` |

远程查看：`ssh -L 18460:127.0.0.1:18460 -L 18461:127.0.0.1:18461 <本机>`。

## 隔离

- 端口只绑 127.0.0.1；不改任何现有 Nginx、Cloudflare Tunnel、容器或数据库。
- `dujiao-shop-preview` 网络关闭 IP 伪装：容器出不了网，连不到 `pay.great-router.com` 和链上 RPC。
- 沙箱收款地址是黑洞地址（TRON `T9yD14…uWwb`、BSC `0x…dEaD`），**切勿向其转账**。
- 「到账」只在沙箱 epusdt 的 SQLite 里把订单置为已支付，由 epusdt 自己的回调 worker 发真实签名回调。
- 运行数据和全部密钥在 `$DJP_STATE`（默认 `/var/lib/dujiao-shop-preview`，0700），不进仓库。

## 网络细节

- `epusdt-sandbox` 共用 `shop` 的网络命名空间，`127.0.0.1:18461` / `127.0.0.1:18460` 在宿主机和容器内一致，
  所以 dujiao-next 渠道的 `gateway_url` 和 `return_url` 只填一套地址。
- epusdt 下单时拒绝回环 / 私网的 `notify_url`（`security.ValidatePublicHTTPURL`），所以预览网络用
  `198.18.46.0/24`（RFC 2544 测试网段），回调地址是 `http://198.18.46.10:18460/api/v1/payments/callback`。
  生产环境用公网域名，没有这个问题。

## 步骤

```bash
python3 -I deploy/preview/setup.py init           # 状态目录、随机密钥、config.yml
python3 -I deploy/preview/setup.py up             # redis + shop + epusdt-sandbox
python3 -I deploy/preview/setup.py sandbox        # epusdt 安装、测试商户、黑洞钱包、固定汇率
python3 -I deploy/preview/setup.py seed           # 测试分类、自动发货商品、测试卡密
python3 -I deploy/preview/setup.py gateway-check  # 按 dujiao-next 的签名直接向沙箱下单（不支付）
# —— 超级管理员本人在后台「支付管理 → 支付渠道」阅读并键入「合规使用声明」——
python3 -I deploy/preview/setup.py channels       # epusdt 渠道：USDT（TRC20）、USDT（BEP20 / BSC）
python3 -I deploy/preview/setup.py e2e            # 下单 → USDT 支付 → 伪造回调被拒 → 模拟到账 → 自动发卡
python3 -I deploy/preview/setup.py abnormal       # 签名错误 / 金额不符 / 重复回调 / 重复付款 / 超时未付
python3 -I deploy/preview/setup.py status
```

合规声明是运营者本人的法律承诺，脚本只检查状态，不代为确认。

`abnormal` 会临时把订单付款超时改成 1 分钟（结束后改回原值，约需 3 分钟），并消耗 2 张测试卡密；
卡密不足时自动补货。

## 需要知道的行为（`abnormal` 实测，dujiao-next v1.6.1）

- 签名错误、金额不符、状态不是已支付的回调一律回 `fail`，订单不变、不发卡。
- 同一回调并发 20 次只发 1 张卡。
- 超时取消后才到账、或同一订单付了两次：支付记录仍显示「成功」但不再发卡，异常标记
  （`exception_code`）只在**支付详情 / 订单详情**里可见，列表页没有提示，需要人工退款或补发。

## 清理

```bash
python3 -I deploy/preview/setup.py down    # 删除容器和网络，保留 /var/lib/dujiao-shop-preview
rm -rf /var/lib/dujiao-shop-preview         # 连同数据和密钥一起删除（不可恢复）
```
