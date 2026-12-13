# 部署

目标形态：**单机常驻服务**（+ 一台热备），业务方通过 `http://<host>:8077` + Bearer key 调用。
主 = mesh-huawei（华为云上海，10.144.144.9）；备 = mesh-tencent / tencent-lh
（10.144.144.1，热备）。gz-cvm（10.144.144.8）已于 2026-11-10 到期退役，
下文 gz-cvm 仅作 systemd 形态的通用参考。

两种宿主形态：

| 宿主 | 进程守护 | 说明 |
|------|----------|------|
| mesh-huawei（systemd） | `slidex-captcha.service` | 主，标准形态，见下文 |
| tencent-lh（systemd） | `slidex-captcha.service` | 备（热备，常驻空闲），同一模板渲染 |
| pxed（supervisor） | `supervisor-slidex-captcha.conf` | 4G 无 swap 共享宿主，**必须**额外装 oom_guard + renderer 限制，见文末 |

## gz-cvm/mesh-huawei 形态（systemd）

mesh-huawei（EasyTier mesh，10.144.144.9，root 直登无 sudo）上 systemd 守护。
单元模板 `@SLIDEX_BIND_HOST@` 按目标机 mesh IP 渲染安装（deploy.sh 自动做）。

## 布局

```
/opt/slidex-captcha/.venv       # uv 建的运行环境（uv venv + pip install wheel）
/opt/slidex-captcha/check/      # deep_check.py 等线上验收工具
/etc/slidex-captcha.env         # 0600：SLIDEX_CAPTCHA_KEYS / SLIDEX_PX_CONCURRENCY / SLIDEX_PX_HEADLESS
                                # 及安全闸：SLIDEX_CDP_ALLOWED_ENDPOINTS（slider_cdp 必须配置，未配即拒）
                                # / SLIDEX_ALLOW_OPEN（默认 0，未配 key 即拒绝启动）/ SLIDEX_MAX_BODY_BYTES
                                # / SLIDEX_MAX_CONCURRENT_PER_KEY（见 env.example 注释）
/etc/systemd/system/slidex-captcha.service
```

## 首次安装（新机器）

```bash
# 1. 基础依赖（按宿主发行版选一套）
# TencentOS/OpenEuler（主 huawei）：
sudo dnf install -y python3.11 uv chromium-headlesschromium Xvfb nss
# Debian/Ubuntu（备 tencent-lh，Debian 13）：包名不同，chromium 在 /usr/bin/chromium
sudo apt install -y python3.11 python3.11-venv chromium xvfb libnss3 uv

# 2. 建环境与目录
sudo mkdir -p /opt/slidex-captcha/check
sudo uv venv /opt/slidex-captcha/.venv --python 3.11

# 3. 服务账号与配置（从模板生成；KEY 自己生成，不要用示例值）
sudo install -m 600 deploy/slidex-captcha.env.example /etc/slidex-captcha.env
sudoedit /etc/slidex-captcha.env        # 填 SLIDEX_CAPTCHA_KEYS
# 单元是**模板**（@SLIDEX_BIND_HOST@ 占位，避免写死某台机的 mesh IP）：
# 按本机 mesh IP 渲染后安装。日常发版用 deploy.sh 会自动做这步。
MESH_IP=<本机 mesh IP，如 10.144.144.9>
sudo sed "s|@SLIDEX_BIND_HOST@|$MESH_IP|g" deploy/slidex-captcha.service \
  | sudo tee /etc/systemd/system/slidex-captcha.service >/dev/null
sudo systemctl daemon-reload && sudo systemctl enable --now slidex-captcha

# 4. HA 探针（探针脚本 + ha-probe.service/timer，repo 为唯一真源）
sudo install -d -m 755 /opt/nace-egress
sudo install -m 700 deploy/ha/health_probe.sh /opt/nace-egress/health_probe.sh
sudo install -m 644 deploy/ha/ha-probe.service deploy/ha/ha-probe.timer /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now ha-probe.timer
```

Playwright 浏览器内核：有外网的机器服务首启会自动下载；mesh-huawei 等
离线机器（CDN 被墙）需本地经代理下载后 scp 预置：

```bash
# 有外网机器：
sudo /opt/slidex-captcha/.venv/bin/python -m playwright install chromium-headless-shell
# 离线机器：本地 curl -C - 断点续传 zip（走 127.0.0.1:7897 代理）→ scp →
# unzip 进 ~/.cache/ms-playwright/chromium_headless_shell-<rev>/（保留内层
# chrome-headless-shell-linux64/ 目录）→ touch INSTALLATION_COMPLETE +
# chmod +x chrome-headless-shell。deploy.sh [4.5/6] 与 sync_standby.sh
# --check 都会预检此目录。
```

## 发布新版本（日常，一键）

仓库根目录：

```bash
./deploy/deploy.sh          # 当前工作区构建 → 上传 → 安装 → 重启 → sha 校验 → deep_check
./deploy/deploy.sh 0.9.3    # 或指定已 tag 的版本
```

脚本做 8 道门禁：本地 `python -m build --wheel` → `scp` 到 `/tmp/` →
**[2.5/6] 渲染并幂等安装 `slidex-captcha.service`（模板 `@SLIDEX_BIND_HOST@`，先备份）** →
`pip/uv install --force-reinstall --no-deps` → `systemctl restart` →
`sha256sum` 对比本地与线上 solver.py → **[4.5/6] playwright 浏览器预检**
（headless shell 缺失直接失败，杜绝 /health 照绿但求解全挂）→
**[5/6] 健康门禁**（`curl -fsS --noproxy '*'` 必须返回且含 `"ok":true`，否则当场
`exit 1`；旧版只打印，服务没起来也继续走）→
跑 `deep_check.py`（23/23 才算过，check 脚本由 deploy.sh 本身从 repo 同步，
仓库是唯一真源）。末尾再幂等安装 HA 探针（`health_probe.sh` + `ha-probe.service/timer`，
内容相同跳过、变了先备份）与**产物保留 timer**（`slidex-retention.service/timer`，
0.16.8 起应装但 deploy.sh 从不装 → 新机/重装后清理静默缺失，现已入门禁）。
数据库快照同步安装、配置和验收见
[`slidex-database-sync.md`](slidex-database-sync.md)。
`SLIDEX_SKIP_DB_SYNC=1`（热备）时不安装而是**显式 `systemctl disable --now`**
停掉 database-sync + retention 两个 timer（两台机器往同一 MangoDrive 前缀写会
互相覆盖；只 echo 不 disable 时上一轮主站部署残留的 timer 仍会按点跑）。

## 线上验收

| 工具 | 用途 |
|------|------|
| `deploy/check/deep_check.py` | 23 项验收：契约边界/上下文卫生/代理铁律/并发隔离/资源泄漏 |
| `GET /health` | `{ok, active_tasks, done_24h, fail_24h, caller_error_24h, types, pigeonw_configured}`（caller_error_24h = 401/4xx 调用方配置错误，单列不进 fail_24h；pigeonw_configured = 是否已配白鸽 key） |

curl 冒烟（以现役主机 mesh-huawei 为例，gz-cvm 已于 2026-11-10 到期退役）：

```bash
curl -s http://10.144.144.9:8077/health
curl -s http://10.144.144.9:8077/v1/solve -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' -d '{"type":"px_press","appId":"PXzC5j78di",...}'
```

## 高可用（热备切换）

主 = mesh-huawei（10.144.144.9），备 = mesh-tencent / tencent-lh（10.144.144.1，
**热备**：服务常驻空闲，切换只改调用方 base URL）。

> 旧备机 mango2（10.144.144.88）已于 2026-11-27 因 EasyTier 被平台 DPI 封号、
> mesh 通道永久消失而退役——「冷备」实为 fiction（切换即失守）。现换 tencent-lh。

- `./deploy/sync_standby.sh`：wheel/env/**systemd 单元（渲染）/check/HA 探针**全量同步
  到备机（探针与单元以 repo 为唯一真源，不再主机间互传）+ 重启 + 自检。
  wheel **默认按当前源码重建**（`SOURCE_DATE_EPOCH` 与 deploy.sh 同 seed），装完
  再比 `slidex/solver.py` 的 sha256——复用 `dist/` 旧轮子会让备机「版本号相同、
  代码不同」；应急可 `SLIDEX_REUSE_WHEEL=1` 复用。
- `./deploy/sync_standby.sh --check`：只自检——版本、env、check、探针、**playwright
  浏览器**、**实测 `GET /health` 返回 ok:true**（任一不过即失败；备机不可达会**响亮报错**）
- 备机探针：`ha-probe.timer`（2min）+ `health_probe.sh`（`deploy/ha/` 入仓；
  `TimeoutStartSec=120`，浏览器预检带 `timeout 60`）。**探针不再把 SELF_IP 回退到
  写死的主站 .9**：主备同装同一份脚本，硬回退会让备机探主机 / mesh 断时探死地址；
  取不到本机 10.144.144.0/24 地址就 logger 告警并跳过（`SLIDEX_SELF_IP` 可覆盖）。
  nace 探测一律 `curl -f` + IPv4 正则（502/错误页不再被当成出口健康）。
- 切换 SOP：调用方 `CAPTCHA_RUN_BASE` 改指 `http://10.144.144.1:8077`
  （备机已常驻，无需手动启服务；切回同理）
- 探针脚本与单元模板改动一律改 `deploy/ha/`，再 `deploy.sh` / `sync_standby.sh`
  推到两台机——**不要再直接改主机上的文件**（那正是酿成 H4 漂移的原因）。

## 运维注意

- **MemoryMax=1200M**：与 co-located 服务共享内存（主 huawei：QQ/ip-pool/decidex/
  docker 共享 2G；备 tencent-lh：4C/3.9G），超限只杀本 cgroup（`OOMPolicy=kill`），
  不波及邻居。改配置先看整机水位。
- **workers=1**：并发求解靠 asyncio + 内部 semaphore（`SLIDEX_PX_CONCURRENCY`），
  不是多进程。浏览器农场是进程内单例，多 worker 会成倍吃内存。
- **密钥轮换**：`SLIDEX_CAPTCHA_KEYS` 逗号分隔多把，轮换时新旧并存、
  发新 key、业务方切换完再删旧 key，改完 `systemctl restart`。
- **服务安全闸（0.16.17）**：未配置任何 key 且未显式 `SLIDEX_ALLOW_OPEN=1` 时
  服务**拒绝启动**（不再默认裸奔开放模式）；`slider_cdp` 的 `cdpEndpoint` 只有命中
  `SLIDEX_CDP_ALLOWED_ENDPOINTS`（逗号分隔 `host:port` / `scheme://host:port[/path]`）
  才放行，**未配置白名单时一律拒绝**（堵 SSRF：防止任意 key 持有者让服务端连内网
  任意 host:port）；请求体超 `SLIDEX_MAX_BODY_BYTES`（默认 1MB）回 413；每个 key 的
  非 PX 并发超 `SLIDEX_MAX_CONCURRENT_PER_KEY`（默认 4）立即回 503 `code=1004`
  让调用方换实例，不在服务端排队。
- **token 型通道（0.16.19：`turnstile` / `cf_clearance`）**：转调白鸽打码平台
  （`slidex.external.pigeonw`），纯 HTTP、不开浏览器。白鸽 key 只在服务端
  `SLIDEX_PIGEONW_KEY`（`/etc/slidex-captcha.env`，0600）；留空不影响启动，任务到达
  即 `pigeonw_not_configured`（不可重试），`/health` 的 `pigeonw_configured` 报 false。
  调用方 payload：`{"type":"turnstile","url":"https://…","sitekey":"0x4AAAA…"
  [,"action","cdata","proxy"]}` / `{"type":"cf_clearance","url":"https://…"[,"proxy"]}`。
  **同出口铁律**：token 与 cf_clearance 绑定解题出口 IP（+ UA）——`proxy` 必须是
  调用方浏览器同出口的上游代理（URL 串或 `{host,port[,type,login,password]}`），
  成功响应原样透出实际解题 `proxy` 与 `userAgent` 供调用方自检。失败 kind：
  `pigeonw_not_configured`（false）/ `pigeonw_timeout`（1002，true）/
  `pigeonw_unsolvable`（true，message 以平台 errorCode 开头，如
  `ERROR_PROXY_REQUIRED`）/ `pigeonw_http_error`（402/403 为 false，其余 true）。
- **磁盘**：wheel 安装只占 ~1M，但整台机磁盘紧张时先清
  `journalctl --vacuum-size=100M` 与浏览器缓存。
- **日志**：`journalctl -u slidex-captcha -f`；只出 token 前缀与长度，
  无完整 cookie/token（代码层保证）。

## pxed 形态（supervisor，低内存宿主）

pxed（mesh 10.144.144.31）无 systemd，走 supervisor；且整机 4G 无 swap、
overcommit=1、与其它服务共存——全局 OOM killer 曾专杀 chromium renderer
（默认 `oom_score_adj=300`，adj 越高越先被杀）。除标准步骤外**必须**做三件事：

### 安装

```bash
# 1. supervisor 程序配置（路径按宿主实际调整）
sudo cp deploy/supervisor-slidex-captcha.conf /personal/pxed/
sudo cp deploy/supervisor-slidex-oom-guard.conf /personal/pxed/
# 把两个文件路径加进 supervisord.conf 的 files= 列表，然后：
sudo supervisorctl reread && sudo supervisorctl update

# 2. oom_guard（每 1s 把 chrome-headless 的 oom_score_adj 钉到 -20，
#    无 CAP_SYS_RESOURCE 时可写到的下限；兜底覆盖 solver 自钉的空档）
sudo install -m 755 deploy/oom_guard.sh /opt/slidex-captcha/bin/oom_guard.sh
```

### pxed 专属环境变量（/etc/slidex-captcha.env）

```bash
SLIDEX_PX_CHROMIUM_ARGS=--renderer-process-limit=4
```

`--renderer-process-limit=4` 不只是省内存：没有它，deep_check B 组
（timezone/UA/locale 等指纹断言）会整组拿空值，22-23/23 → 15/23。
solver 通过 `SLIDEX_PX_CHROMIUM_ARGS` 透传（`_env_chromium_args()`）。

### 三层 OOM 防护（根因：dmesg 122 次 CONSTRAINT_NONE oom-killer 事件）

1. **oom_guard**（supervisor 程序，1s 循环）——兜底；
2. **solver 自钉** `_pin_oom_score_adj()`——launch 后、每个任务 new_context 前各钉一轮
   （新 fork 的 renderer 默认 adj=300，是 OOM 首选祭品）；
3. **renderer-process-limit=4**——限制 renderer 总量，兼保指纹断言。

注意 pxed 容器缺 `CAP_SYS_RESOURCE`：`oom_score_adj` 只能写到 **-20**
（supervisor 主进程的 adj），写 -500 会 EACCES——这是设计内行为，
guard 与 solver 的默认值都是 -20。


---

## mango-drive 异地归档（不可再生数据保底）

把站上**不可再生**的数据（love 二进制、ip-pool DB 历史快照）归档到东京
aws-tokyo 的 OpenList（mango-drive），路径 `/archive/<域名>/`。

| 脚本 | 跑在哪 | 作用 |
|---|---|---|
| `upload-chunked.py` | 站点 | 32MB 分片 + 4 并发上传；每片上传后**轮询远端 size 直到与本地一致**（OpenList 的 PUT 是**异步落盘**，HTTP 200 只表示请求体收完）；全 part 校验通过才写 `.manifest.json`。**凭据经 `curl --config -` 从 stdin 传**，不再留在 argv（`ps` 对同机所有用户可见） |
| `upload-chain.sh` | 站点 | 等当前 `upload-chunked.py` 退出后串行传下一份归档 |
| `resume-archives.sh` | 站点 | **断点续传收尾**：传完剩余归档并打印远端清单 |
| `restore-archive.sh` | 任意 | 下载 part → 校验 sha → 拼接 → 比对 manifest |
| `post-unfreeze-check.sh` | **本机 Mac** | EIP 解冻后一键复核 + 触发续传 |

### 关键纪律

1. **大文件必须带 `--resume`** —— 断了重跑只补缺片，零重传。
2. **不能只凭 HTTP 200 判成功** —— ≥32MB 的 PUT 必须轮询远端 size。
3. **不能用裸 `pgrep -f "upload-chunked.py"`** —— 会自匹配调用它的 shell，
   接力永不触发。正确写法用**方括号技巧**让模式文本不自匹配：
   `pkill -f "[u]pload-chunked[.]py"`（`post-unfreeze-check.sh` 已如此）。
   `restore-archive.sh` / `resume-archives.sh` 的 token 也不再进 curl argv：
   登录密码在 Python 内读文件，API 调用走 urllib，token 仅经子进程环境传递。
4. **链路天花板 ~126–186 KB/s**（本机 EIP 出口限速），`--jobs 4` 是甜点，
   加到 8 反而倒退。**1.85G ≈ 2.6 小时**，排期时别当分钟级操作。
5. **`--resume` 只跳过「远端 size == 本地 size」的 part** —— 被中断留下的
   **截断片**（如 27MB/32MB）size 不等，会被 PUT **覆盖重传**。
   → **「已传 N 片」≠「只补 N 片」**，验收要逐片比 size，不能数个数。
6. **看进度别用 `fs/get` 的 size** —— OpenList PUT 异步落盘，size 会一直
   滞后到云盘写完才跳变。真实进度看 **curl 的 Send-Q 是否排空**
   （`ss -tn | grep 5244`）+ **站点 `tun0` 的 TX 增量**：
   ```bash
   a=$(awk '/tun0/{print $10}' /proc/net/dev); sleep 60
   b=$(awk '/tun0/{print $10}' /proc/net/dev)
   echo "$(( (b-a)/1024/60 )) KB/s"
   ```
   `curl` 的 `rchar` 到 32MB 只说明**请求体读完了**，不代表远端已落盘。

### 2026-12-02 EIP 欠费冻结事故后的恢复

站点 EIP 因**账户欠费**被锁（`status: FREEZED` + `lock_status: ARREAR`），
整机公网失联但实例健康。华为云**没有解冻 API**，只能控制台充值。

```bash
# 1. 控制台充值 → 2. 等 5-30 分钟解冻（ShowPublicip 的 lock_status 清空）
# 3. 本机跑：
bash deploy/post-unfreeze-check.sh     # 0=已解冻且续传已触发 / 2=还没解冻 / 3=站点未通
# 4. 站点上看进度：
ssh huawei-vps 'tail -f /tmp/resume.log'
```

**实测（2026-12-02）**：03:28:26 解冻（`status: ACTIVE`）→ 03:30:41 续传启动
→ 12 片完整片正确 SKIP、`part008–011` 4 片截断片覆盖重传 → 解冻后链路速率
**~214 KB/s**（与 EIP `size: 2` 的 2 Mbit/s 上限吻合，**解冻并未解除带宽限制**）。

详见 [[Note/Infra/华为云上海 Flexus VPS 运维]] §EIP 欠费冻结。
