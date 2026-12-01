# QQ Live Bot

QQ 官方机器人 + 阿里云视频直播 URL 鉴权（Type A），首个可运行版本。
不调用阿里云创建流 API：OBS 开始推流时才真正产生直播。机器人使用 QQ WebSocket Gateway
接收私聊、群 @ 消息及已开通全量权限的普通群命令，无需开放服务器端口。管理员私聊创建直播时，尝试主动向指定群发送播放地址。

## 1Panel / Docker Compose

1. 将本仓库放在服务器 `/opt/qq-live-bot`。保留已有 `.env` 和 `data/`。
2. 首次配置时执行 `cp -n .env.example .env`，在服务器编辑 `.env`，不要提交或上传密钥。
3. 在 1Panel 终端执行：

   ```bash
   cd /opt/qq-live-bot
   chmod 600 .env
   mkdir -p data
   chown -R 10001:10001 data
   chmod 700 data
   docker compose config --quiet
   docker compose up -d --build
   docker compose logs -f --tail=50
   ```

   或在 1Panel「容器 → 编排」中选择该目录的 `docker-compose.yml`，创建并启动编排。
   日志出现 `QQ Gateway connected` 表示网关已就绪。
   容器以非 root 用户运行；数据库和网关会话均保存在 `./data`。
4. 如果管理员 OpenID 尚未填好，私聊机器人发送 `/whoami`，再在目标群 @机器人发送
   `/whoami`。将三项不同的 OpenID 填入 `.env`，执行
   `docker compose up -d --force-recreate`。空值不会授予任何直播权限。

## 配置

| 变量 | 说明 |
|---|---|
| QQ_APP_ID / QQ_CLIENT_SECRET | QQ 官方机器人凭据 |
| ADMIN_C2C_OPENID | 管理员私聊 OpenID |
| ADMIN_GROUP_MEMBER_OPENID | 管理员在目标群中的成员 OpenID |
| TARGET_GROUP_OPENID | 允许操作的群 OpenID |
| PUSH_DOMAIN / PULL_DOMAIN | 阿里云已关联的推流 / 播放域名，不含协议或路径 |
| PUSH_AUTH_KEY / PULL_AUTH_KEY | 各自域名的 Type A 鉴权密钥，必须不同 |
| APP_NAME / STREAM_PREFIX | 默认 live / class |
| PUSH_SCHEME / PULL_SCHEME / PULL_SUFFIX | 默认 rtmp / https / .m3u8 |
| PUSH_TIMESTAMP_OFFSET_SECONDS / PULL_TIMESTAMP_OFFSET_SECONDS | 默认 0 / 7200 |
| ALIBABA_CLOUD_ACCESS_KEY_ID / ALIBABA_CLOUD_ACCESS_KEY_SECRET | 状态查询专用 RAM AccessKey，不是推播流鉴权主密钥 |
| ALIBABA_CLOUD_REGION_ID | 阿里云直播中心的地域 ID，例如 cn-shanghai |

请在阿里云直播控制台为推流和播放分别启用 URL 鉴权，并设置合适的有效期。
实际过期时间 = 生成时间 + 时间戳偏移 + 控制台配置的鉴权有效期。
生成地址不意味着已检查域名、证书、推流权限或播放状态。
参见[阿里云签名说明](https://www.alibabacloud.com/help/en/live/user-guide/url-signing)。

## 命令

直播命令仅配置的管理员可用，赛程查询也允许目标群成员使用。
在 QQ 开放平台开通读取全部群消息权限，并由群主在目标群开启机器人「获取群内全部消息」后，
可以直接发送 `/live`、`/play`、`/schedule` 等，无需 @机器人。
未开通全量权限的群仍可使用原有 @ 命令。普通群聊不记录、不处理；全量消息只在配置的目标群响应命令。

| 命令 | 私聊 | 指定群 |
|---|---|---|
| /live（/开播） | 创建新流，分别发送推流及播放地址，并主动向指定群发送播放地址 | 创建新流，只返回播放地址 |
| /push | 返回当前 OBS 推流地址 | 拒绝 |
| /play | 当前播放地址 | 当前播放地址 |
| /status | 查询最近创建的流在阿里云的实际状态 | 同左 |
| /schedule | 下一场 F1 周末的各节赛程 | 同左 |
| /next | 下一节 F1 比赛时段与倒计时 | 同左 |

`/whoami` 与 `/help` 可供身份配置使用。旧中文命令 `/推流地址`、`/播放地址`、`/直播状态`、`/帮助` 仍可用；开播使用 `/开播`，不再接受旧的创建命令。
其他群、非管理员不会收到任何直播地址。
每条链接独占一条纯文本消息，便于在 QQ 中复制。推流地址只在管理员私聊中生成和返回，
不会主动发送到群，不写入数据库或应用日志。
群内播放链接一律使用主动文本消息，不与原消息绑定，避免 QQ 自动 @ 发令者。
主动群消息受到 QQ 平台权限、群设置及发送额度限制。若发送未确认，机器人会提示；
可以从管理员私聊复制单独的播放链接，不会降级为带 @ 的群链接。
在 OBS 的自定义直播服务中，按需要将 RTMP 地址拆为服务器地址与含鉴权参数的流密钥。

每次发送 `/live` 或 `/开播` 都会创建新流；查询同一场直播请使用 `/push` 或 `/play`。
新建只改变本地记录，不会远程停止 OBS，也不会撤销已经发出的签名 URL。
HLS 播放在签名过期后可能中断，可重新向机器人获取播放地址。

## 直播状态配置（可选）

在阿里云 RAM 控制台为机器人单独创建仅支持 OpenAPI 访问的用户，创建 AccessKey，
并授予以下自定义只读权限策略：

```json
{
  "Version": "1",
  "Statement": [{
    "Effect": "Allow",
    "Action": [
      "live:DescribeLiveStreamState",
      "live:DescribeLiveStreamsOnlineList"
    ],
    "Resource": "*"
  }]
}
```

将 AccessKey ID、AccessKey Secret 与直播中心所在地域 ID 填入服务器 `.env` 的
`ALIBABA_CLOUD_ACCESS_KEY_ID`、`ALIBABA_CLOUD_ACCESS_KEY_SECRET`、`ALIBABA_CLOUD_REGION_ID`。
不要使用主账号 AccessKey，也不要将密钥发给他人或提交到 Git。

使用 `docker compose up -d --build` 更新容器后，发送 `/status` 查询。
在线时返回开始推流时间、直播时长，以及阿里云提供的分辨率、帧率、视频编码和音视频码率。
码率字段可能需要阿里云开通白名单；缺失时不显示，不使用 OBS 设定值代替实测值。
未配置、API 查询失败和实际未推流分别提示，在线但详情查询失败时仍显示在线。
不会拉取视频内容、改变云端配置或返回 API 中的推流 URL、IP 地址。

## F1 赛程提醒

使用 [Jolpica F1](https://github.com/jolpica/jolpica-f1) 公开赛程，查询与自动提醒均使用北京时间。
包含练习赛、冲刺排位、冲刺赛、排位赛和正赛；未公布具体时间的场次不会触发提醒。
在指定群每节赛前 30 分钟默认主动发送一次通知。可修改 `.env`：

```env
F1_REMINDERS_ENABLED=true
F1_REMINDER_MINUTES=30
```

例如 `F1_REMINDER_MINUTES=30,5` 表示提前 30 分钟和 5 分钟各提醒一次。
设为 `false` 关闭自动提醒，查询命令仍可使用。
赛程每 15 分钟刷新，提醒每 30 秒检查；已尝试的提醒保存在 `data/f1.db`，容器重启不会重复发送。
QQ 主动群消息仍受平台权限和额度限制，发送未确认时不会自动重复发送。赛程源不可用时会暂停提醒。

## 本地测试

```bash
python -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
```

测试使用实际 SDK 1.2.2、模拟 QQ HTTP 响应、临时 SQLite 及临时网关会话文件，
不需要真实账号或网络连接。实际 QQ 收发和 OBS 播放须部署后验收。

## 架构

- `bot.py`：SDK Gateway、EventParser、被动回复、指定群主动通知和会话恢复。
- `commands.py`：直播指令及管理员权限策略，与 QQ 网络传输解耦。
- `live.py`：阿里云签名、SQLite 直播记录、云端只读状态查询。
- `f1.py`：F1 赛历、北京时间换算及持久化提醒。
