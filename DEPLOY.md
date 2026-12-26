# 公网部署指南（Render / Railway）

> **当前已部署**：<https://slowquery-lab.onrender.com>（Render Blueprint，仓库 `ziyemumu/zuoye`，分支 `main`；2026-12-26 线上复测通过）。

本项目是纯 Python 标准库 + SQLite，无第三方依赖；`app.py` 默认监听 `0.0.0.0` 并读取环境变量 `PORT`，`data/` 在启动时自动创建。仓库已带有：

- `requirements.txt`：空依赖，供 PaaS 识别 Python 项目
- `Procfile`：`web: python app.py --host 0.0.0.0`（Railway 等自动读取）
- `render.yaml`：Render Blueprint（免费 Web Service，启动命令同上）
- `DEPLOY.md`：本文件

> 中国大陆访问 Render / Railway 可能较慢或不稳定；若批改期间访问不稳定，建议改用国内云服务器（见 [README.md](README.md) 第六节）。

## 0. 推送前必做：保护密钥

- `.env` 含 `LLM_API_KEY`，已被 `.gitignore` 忽略，**不要提交、不要打包**。
- 推送前执行 `git ls-files | Select-String "env$"`，确认列表里只有 `.env.example`。
- 平台上的变量请通过 Dashboard 的 Environment Variables 设置，不要写进 YAML/代码。
- 该 Key 曾在聊天中出现过，建议先去 DeepSeek 控制台新建一个**低额度** Key 专用于部署。

## 1. 创建 GitHub 仓库并推送

本地仓库已初始化 `main` 分支并完成首次提交。在 GitHub 新建一个空仓库后执行：

```powershell
cd C:\Users\dwc\.dsh\profiles\desktop\slowquery-lab
git remote add origin https://github.com/<你的用户名>/<仓库名>.git
git branch -M main
git push -u origin main
```

如果提示登录，按浏览器/PAT 提示授权即可。仓库建议设为 **Public**（Render/Railway 免费方案通常要求公开仓库；私有仓库可能需付费账户）。

## 2. Render 部署（推荐）

### 方式 A：Blueprint（使用 `render.yaml`）

1. 打开 <https://dashboard.render.com>，选择 **New + → Blueprint**；
2. 连接 GitHub 并选择刚推送的仓库，Render 会读取 `render.yaml`；
3. 应用时按提示填写 `LLM_API_KEY`（`sync: false` 的密钥变量）；
4. 点击 Apply，等待部署完成。

> 如果 Blueprint 因 `plan: free` 或 YAML 字段校验失败，直接改用下面的方式 B，不要纠缠。

### 方式 B：手动创建 Web Service

1. **New + → Web Service**，连接 GitHub 仓库；
2. Name 随意（如 `slowquery-lab`），Language 选 **Python 3**，Region 可选 Singapore，Instance Type 选 **Free**；
3. **Build Command**：`pip install -r requirements.txt`
4. **Start Command**：`python app.py --host 0.0.0.0`
   （Render 会自动注入 `PORT` 环境变量；如果平台未注入，改成 `python app.py --host 0.0.0.0 --port $PORT`）
5. Environment Variables 添加：

   | Key | Value |
   | --- | --- |
   | `LLM_API_KEY` | DeepSeek 新 Key（secret） |
   | `LLM_BASE_URL` | `https://api.deepseek.com` |
   | `LLM_MODEL` | `deepseek-chat` |
   | `PYTHONIOENCODING` | `utf-8` |

6. 点击 **Create Web Service**，等待日志出现 `Live`，得到 `https://<service>.onrender.com`。

**Render 免费实例的注意点**：空闲约 15 分钟后休眠，首次打开需等待约 30–60 秒冷启动；磁盘在重启/重新部署后重置，`data/` 会自动重建（首次启动约 1–3 秒），无需手工上传数据库文件。

## 3. Railway 部署（备选）

1. 打开 <https://railway.app>，**New Project → Deploy from GitHub repo**，选择仓库；
2. Nixpacks 会自动识别 Python 并读取 `Procfile`；若没有识别到，可在 **Settings → Deploy → Custom Start Command** 填：`python app.py --host 0.0.0.0`；
3. 在 **Variables** 添加 `LLM_API_KEY`、`LLM_BASE_URL=https://api.deepseek.com`、`LLM_MODEL=deepseek-chat`、`PYTHONIOENCODING=utf-8`；Railway 会自动注入 `PORT`；
4. 在 **Settings → Networking → Generate Domain** 生成 `https://...up.railway.app`；
5. 注意 Railway 的试用/计费政策以控制台当前显示为准；磁盘为临时盘，重启后 `data/` 自动重建。

## 4. 部署后验证（必须逐项做）

```powershell
# 1) 健康检查（替换成你的公网地址）
Invoke-RestMethod https://<你的域名>/api/health | ConvertTo-Json -Depth 5
```

确认：`ok=True`、`llm.configured=True`、`llm.mode=llm`、`llm.model=deepseek-chat`。

浏览器打开首页，逐项操作：

1. 顶部显示「大模型评审 · deepseek-chat」；
2. 「慢查询诊断」选 Q01，勾选 `FULL_SCAN`，提交得 100 分；
3. 「索引方案与仿真」点「载入参考方案」，仿真得到 85.4 分（A）、11/13 达标；
4. 「RAG 变更评审」点「开始评审」，应出现「有条件通过（0 阻断）」、大模型补充意见带「大模型补充」标记；逐条勾选并填写带条款编号的说明（如 `[sla-5.1]`），确认后生成变更单；
5. 在「知识库」搜索「写放大」，应命中 10 个片段。

最后把公网 URL 填进单独提交的报告与提交页（报告含个人信息，不随公开仓库分发）。

## 5. 常见问题

| 现象 | 处理 |
| --- | --- |
| 顶部显示「规则引擎 + 检索」而不是大模型 | 未设置 `LLM_API_KEY` 或变量未生效；检查 `/api/health` 的 `llm.configured`，修改变量后需重启/重新部署 |
| 构建报找不到 `requirements.txt` | 确认该文件已提交并推送（`git ls-files` 应包含它） |
| 启动失败 / 健康检查超时 | 确认 Start Command 为 `python app.py --host 0.0.0.0`，且平台已注入 `PORT`；查看部署日志中是否有 `data/` 写权限错误 |
| 首次打开很慢 | Render 免费实例冷启动 + 重建 SQLite 数据集，等 30–60 秒后刷新 |
| 评审时提示大模型调用失败 | 检查 Key 余额/额度、`LLM_BASE_URL` 是否带多余路径；系统会自动降级为规则 + 检索，不会整体报错 |
| 页面公开后被滥用额度 | 用低额度 Key；批改结束后在平台删除服务或停用 Key；本项目无登录鉴权 |

更完整的本地运行、场景与 API 说明见 [README.md](README.md)。
