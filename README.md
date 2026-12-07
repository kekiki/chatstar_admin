# ChatStar Admin - 管理后台

##在虚拟环境运行项目
1.进入你的项目文件夹
```bash
cd ~/你的项目文件夹
# 在项目目录执行
pyenv local 3.12.13
cat .python-version

```

2. 创建名为 .venv 可访问全局包的虚拟环境
```bash
python -m venv .venv --system-site-packages
```

3.激活虚拟环境（Mac zsh）,激活成功后，终端前缀会出现 (venv) 标识。
```bash
source .venv/bin/activate
```

4.在虚拟环境里执行 Python /pip 命令
```bash
python -m pip install -r requirements.txt
```

5.退出虚拟环境
```bash
deactivate
```

## Fly.io 部署与访问

`chatstar-admin` 是独立的 Fly App，部署在新加坡（`sin`），使用单实例、单 worker、`shared-cpu-1x / 256 MB`。空闲时自动停机，访问时唤醒。后台继续连接现有 PostgreSQL 和 R2，不需要另建数据库或挂载 Fly Volume。

正式入口：<https://admin.chatstarapp.xyz/login>。直接用后台账号和密码登录。Cloudflare 继续提供 DNS 和 HTTPS 代理，但 `ChatStar Admin` 的专用 Bypass 策略不会要求额外登录。源站拒绝以 `chatstar-admin.fly.dev` 为 Host 的后台请求。

### 人员和后台账号

需要创建或更新后台账号时，在本地激活 Python 环境后运行：

```bash
python init_admin.py --username <用户名>
python init_admin.py --username <用户名> --rotate-password
```

脚本会提示输入密码；不要把密码写进命令、`.env` 或 Git。失败登录会记录来源地址，不记录用户名或密码。同一账号 5 次失败后冷却 5 分钟，并同时限制单来源和整个实例的登录请求频率。限流数据存放在单实例内存里，会随实例重启清空。

### 更新部署

```bash
flyctl deploy --remote-only --ha=false --no-public-ips
```

`--no-public-ips` 阻止自动分配额外的 IP，不移除为此域名配置的现有共享 IPv4。`fly.toml` 当前用 `CF_ACCESS_REQUIRED=0` 关闭源站的 Access 令牌验证；HTTPS、安全 Cookie、后端认证和登录限流保持开启。不要在 Bypass 仍生效时回滚到未加强登录保护的版本。若恢复 Access，先启用源站令牌验证，再从 `ChatStar Admin` 应用移除专用 Bypass 策略。Fly Secrets 注入数据库、R2 凭据和独立的后台 `SECRET_KEY`；不要把 `.env` 放进镜像。

保留 Cloudflare 的代理 A 记录及 Fly 的 `_acme-challenge.admin`、`_fly-ownership.admin` 验证记录。若代表性的视频上传或订单导出遇到内存不足，可将 `fly.toml` 的 `memory` 改为 `512mb` 后重新部署。

## 模拟通话 / 录播媒体

域名配置 `R2_PUBLIC_DOMAIN`、`MEDIA_PLAYBACK_BASE_URL`、`MEDIA_LEGACY_BASE_URLS` 与 API 保持一致。管理后台只对配置所管理的通话/录播视频保存 R2 对象键，列表和预览仍使用完整 URL。先部署支持对象键的 API 再部署后台；存量回填由 API 仓库的脚本另行执行，不会随后台启动修改数据。普通媒体、封面和头像会在显示时解析到当前 `R2_PUBLIC_DOMAIN`；无需批量改写这些旧链接。

## 功能特性

### 🎯 核心功能
- **实时看板** - 多维度数据可视化展示
  - 新增付费趋势图
  - 总付费统计
  - 新增用户趋势
  - 日活用户统计
  - 新增付费用户
  - 总付费金额

- **用户管理** - 完整的用户生命周期管理
  - 用户列表查看（支持分页、搜索、筛选）
  - 全字段模糊搜索
  - 注册时间区间筛选

- **主播管理** - 主播账号管理
  - 主播列表查看（支持分页、搜索、筛选）
  - 全字段模糊搜索
  - 收入统计

- **订单管理** - 订单全流程管理
  - 订单列表查看（支持分页、搜索、筛选）
  - 订单状态筛选
  - 支付时间区间筛选
  - 订单数据导出（Excel）

- **应用配置** - 多应用管理
  - 应用列表管理
  - 应用配置管理
  - 应用密钥管理
  - 应用状态控制

## 技术栈

### 后端
- **框架**: FastAPI
- **ORM**: SQLAlchemy
- **认证**: JWT (python-jose)
- **密码加密**: Passlib (bcrypt)
- **数据库**: SQLite (可配置PostgreSQL)
- **模板引擎**: Jinja2
- **Excel导出**: openpyxl
