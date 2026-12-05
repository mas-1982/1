# 售后管理智能体 · 第一期

客户通过微信、电话、邮件联系售后时，先由 AI 判断是否真的需要报修：不会操作、操作不当的问题
直接匹配操作指导、生成回复由客服发送，不占用售后工程师；真正的故障再自动整理成结构化工单，追溯到具体设备，
走完「报修 → 确认 → 派工 → 维修 → 回访 → 关闭」闭环，并从积累的数据中发现
共性设计问题。

---

## 一、功能

| 环节 | 系统做什么 | AI 参与方式 |
|---|---|---|
| 来访分流 | 判断是「报修 / 操作咨询 / 其他」。操作问题匹配操作指导知识库生成回复；拿不准一律按报修 | AI 自动分流，客服可一键改判转报修 |
| 报修录入 | 粘贴微信文字/邮件，上传截图、照片、录音 | AI 自动：识别是否报修、提取设备编号/客户/现象/是否停机，列出缺失信息并生成追问话术 |
| 设备追溯 | 编号命中台账自动关联设备档案；编号报错一两位或只说了客户名时给出候选 | AI 自动（命中时）/ 人确认（候选时） |
| 问题定位 | 按「模块/部件」两级分类 | AI 建议，工程师确认 |
| 紧急度 | 一般 / 紧急 / 停线 | AI 建议，识别到停线自动升级 |
| 派工 | 推荐处理过同类问题、手上工单少的工程师 | AI 建议，人确认 |
| 维修方案 | 检索相似历史案例，给出排查方向 | 人决策，AI 提供依据 |
| 回访 | 生成回访话术；粘贴客户回复后自动解析结果 | AI 自动 |
| 闭环判断 | 未解决自动重开、回到报修并升级紧急度；部分解决由人选择；态度类投诉提醒负责人 | AI 建议 / 自动重开 |
| 设计迭代 | 同型号同部位反复出问题时预警，列出主要原因 | AI 发现，人决策是否改设计 |

另外：
- **统计看板**：一次修复率、平均处理时长、响应时长、满意度、不满意原因、按模块/部位/型号分布、近 12 个月趋势
- **AI 纠正样本**：工程师每次修改 AI 的判断都会记录，可导出用于改进提示词或微调本地模型
- **三种角色**：售后工程师（全流程）、销售工程师（录入报修、回访）、设计工程师（查看全部数据和看板）

---

## 二、快速体验（离线演示模式，不需要模型）

需要 Python 3.10 及以上。

```bash
pip install -r requirements.txt
python manage.py seed-demo          # 生成 1000 台设备、90 条历史案例、120 条已分流咨询、4 条待处理报修、2 条待回复咨询
uvicorn app.main:app --port 8000
```

浏览器打开 http://localhost:8000 ，演示账号密码均为 `demo123`：

| 账号 | 角色 |
|---|---|
| admin | 管理员 |
| liu / zang | 售后工程师 |
| gu | 销售工程师 |
| yan | 设计工程师 |

演示数据里埋了一个共性问题（MA-260R 型号的卡盘），在「统计看板」能看到预警。

---

## 三、正式部署

### 1. 服务器

一台内网电脑或服务器即可（Windows / Linux 都行），2 核 4G 足够。
如果要跑本地大模型，需要另一台带 GPU 的机器（见第 4 步）。

### 2. 安装并启动

**Windows**：双击 `start.bat`
**Linux**：`bash start.sh`

首次运行会自动安装依赖、生成 `.env` 配置文件、提示你创建管理员账号。
之后用同事的电脑浏览器访问 `http://服务器IP:8000`。

> 正式使用前请打开 `.env`，把 `SECRET_KEY` 改成一串随机字符。

**Docker**（可选）：
```bash
docker build -t aftersales .
docker run -d -p 8000:8000 -v /srv/aftersales:/data --env-file .env --name aftersales aftersales
docker exec -it aftersales python manage.py init
```

### 3. 导入数据

管理员登录后进入「数据导入」，按顺序：

1. **设备台账**：从 ERP 导出 Excel，必须有「设备编号」列（列名可以是 设备编号/编号/铭牌编号/机号），其他列可选
2. **历史维修记录表**：工程师整理过的表格，一行一条，有「原因」「处理方式」的会成为 AI 检索的案例
3. **历史截图/录音**：没整理的微信截图、录音直接批量上传，每个文件生成一张工单，再逐条确认

页面上可以下载两种表格的模板。也可以用命令行：
```bash
python manage.py import-devices 设备台账.xlsx
python manage.py import-history 历史维修记录.xlsx
```

然后在「设置」中给售后、销售、设计同事添加账号。

### 4. 接入大模型

打开 `.env`，按需选择：

**方案 A：原型期用云端（通义千问）**
```
LLM_PROVIDER=openai
LLM_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1
LLM_API_KEY=你的 API Key
LLM_MODEL=qwen-plus
LLM_VISION_MODEL=qwen-vl-max
```
API Key 在阿里云百炼控制台申请。注意：此方案下客户报修内容会发送到云端，建议原型期使用脱敏或测试数据。

**方案 B：正式上线用本地模型（数据不出内网）**

在内网 GPU 服务器上用 Ollama 或 vLLM 运行 Qwen 多模态模型（显存 16G 以上可跑 7B 版本），然后只改地址和模型名：
```
LLM_PROVIDER=openai
LLM_BASE_URL=http://GPU服务器IP:11434/v1
LLM_API_KEY=
LLM_MODEL=qwen2.5vl:7b
LLM_VISION_MODEL=qwen2.5vl:7b
```
代码不用改。改完重启服务，在「设置 → 测试连接」确认可用。

模型调用失败时，系统会自动回落到规则提取，流程不会中断。

### 5. 录音转写（可选）

电话录音要自动转文字，推荐本地转写：
```bash
pip install faster-whisper
```
`.env` 中设置 `ASR_PROVIDER=faster_whisper`，`ASR_MODEL=small`（CPU 可跑）或 `large-v3`（有 GPU 时更准）。
首次转写会下载模型，需要能访问外网一次；内网环境可提前把模型文件拷进来。

微信语音（.silk/.amr）建议先在手机上转成文字或导出为 mp3 再上传。

### 6. 备份

所有数据（数据库 + 上传的截图录音）都在 `data/` 目录，定期复制这个目录即可。

---

## 四、日常使用流程

1. **录入**：销售或售后收到微信/电话/邮件，点「录入报修」，粘贴原文、上传截图或录音
2. **确认**：售后工程师在工作台的「待确认」里打开工单，核对 AI 的判断（设备、部位、紧急度），必要时把追问话术复制发给客户；确认时可直接派工
3. **维修**：处理人填写实际原因、处理方式、更换备件、耗时
4. **回访**：维修完成 3 天后出现在「到期待回访」；生成话术发给客户，把客户回复粘贴回来，AI 自动填写结果
5. **闭环**：未解决自动重开回到第 2 步；已解决关闭
6. **改进**：设计工程师定期看「统计看板」的共性问题预警，决定是否改设计

---

## 五、可调整的地方

- **问题部位分类**：在 `data/taxonomy.json` 中按同样结构修改（默认分类见 `app/taxonomy.py`）。分类定下来后尽量别频繁改名，否则历史统计会断档
- **预警阈值、回访天数**：`.env` 中的 `ALERT_THRESHOLD`、`ALERT_WINDOW_DAYS`、`FOLLOWUP_AFTER_DAYS`
- **提示词**：`app/ai.py` 顶部的 `EXTRACT_SYSTEM` 等，可参考导出的 AI 纠正样本调整

## 六、常用命令

```bash
python manage.py init                       # 初始化并创建管理员
python manage.py adduser 用户名 姓名 角色    # 角色：admin / aftersales / design / sales
python manage.py resetpw 用户名              # 重置密码
python manage.py check-ai                   # 测试模型连接
python -m pytest -q                         # 运行自动化测试
```

## 七、目录结构

```
app/
  main.py        网页路由
  services.py    业务流程：工单、追溯、回访闭环、统计、导入
  ai.py          AI 能力：信息提取、排查建议、回访话术、回复解析（含离线规则）
  llm.py         大模型接口（OpenAI 兼容，云端/本地通用）
  asr.py         录音转写
  search.py      相似案例检索（本地运行，不依赖外部服务）
  taxonomy.py    问题部位分类与业务枚举
  guides.py      操作指导知识库（可用 data/guides.json 覆盖）
  db.py          数据库表结构
  templates/     页面
manage.py        命令行工具
tests/           自动化测试
```

## 八、后续可以做（第二、三期）

- 接企业微信：客户消息自动进入系统，追问和回访直接从系统发出
- 电话系统录音自动拉取
- 部件清单 / 图纸关联到设备档案，诊断精确到零件
- 改进单流转与改进效果跟踪（改进后的设备故障率是否下降）

---

## 在线演示部署（GitHub + Render / Codespaces）

> 云端演示只用离线规则模式和模拟数据。不要把 `.env`、API Key 或真实客户数据提交到仓库，`.gitignore` 已排除它们。

**Render（固定网址）**：登录 render.com，用 GitHub 账号授权，选 “New → Blueprint”，选择本仓库（配置文件 render.yaml 在仓库根目录，已指定本目录），按默认配置创建。几分钟后会得到一个 `https://xxx.onrender.com` 网址，演示账号同上（密码 `demo123`）。免费版闲置 15 分钟后会休眠，下次打开约需 1 分钟唤醒；重启后演示数据会重新生成。

**GitHub Codespaces（临时运行）**：在仓库页面点 “Code → Codespaces → Create codespace”，在终端运行 `cd aftersales-agent && pip install -r requirements.txt && sh deploy/start-demo.sh`，然后打开 8000 端口。用完记得停止 Codespace，免费额度每月有限。
