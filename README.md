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

`chatstar-admin` 是独立的私有 Fly App，部署在新加坡（`sin`），单实例、单 worker，
使用 `shared-cpu-1x / 256 MB`。空闲时停机，收到 Flycast 请求后自动启动。
后台继续连接现有 PostgreSQL 和 R2，不需要另建数据库或挂载 Fly Volume。

在已登录对应 Fly 组织的电脑上运行（使用 Flycast 地址，不用 `.internal`，以便唤醒停机的机器）：

```bash
flyctl proxy 18080:80 chatstar-admin.flycast -a chatstar-admin
```

保持该终端运行，浏览器打开 <http://127.0.0.1:18080/login>，使用已有的后台账号登录。
使用完毕可按 `Ctrl+C` 关闭本地代理。无需给后台分配公网 IP。

从本目录发布更新：

```bash
flyctl deploy --remote-only --ha=false --no-public-ips
```

数据库、R2 凭据和独立的后台 `SECRET_KEY` 通过 Fly Secrets 注入；不要把 `.env` 加到镜像或提交到 Git。
如果代表性的视频上传或订单导出遇到内存不足，将 `fly.toml` 中的 `memory` 改成 `512mb` 后重新部署即可。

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
