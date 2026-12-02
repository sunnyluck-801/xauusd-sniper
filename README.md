# XAUUSD (伦敦金) 15分钟云端智能狙击与飞书响铃系统

本仓库实现**电脑关机/断网状态下**，由 GitHub 云端每 15 分钟自动扫描现货伦敦金（XAUUSD）全周期结构，并在触发高胜率信号时推送飞书响铃卡片。

## 运行规则
- **活跃时段**：北京时间周一至周五 **09:00 – 24:00**（凌晨 00:05–08:59 及周末休市完全静默）。
- **静默与响铃策略**：
  - 平时震荡/夹心层/飞刀时段（评分 < 80分 且未破位）：**完全静默，不发消息不打扰**。
  - 仅在以下两种高价值时刻发送飞书卡片并 `@所有人` 响铃：
    1. **🟢 A+级现价顺势信号（评分 ≥ 80分 且 5m确认K线已收定）**
    2. **⚡ 关键箱体高低点 / 15m与5m核心均线放量真突破/破位**
- **双引擎容灾**：优先直连现货黄金分钟源，海外节点超时自动无缝切换 Swissquote 现货校准 + Yahoo 国际黄金分钟源。

## 2分钟零代码部署到 GitHub 云端步骤
1. 登录 [github.com](https://github.com) 新建一个仓库（例如命名为 `xauusd-feishu-sniper`，选 **Public** 即可享受永久无限免费运行分钟数；Webhook 存放在加密 Secrets 中不会泄露）。
2. 在新建的仓库页面点击 **uploading an existing file**，将本文件夹内的：
   - `xauusd_cloud_monitor.py`
   - `.github/workflows/xauusd_monitor.yml`（注意保持 `.github/workflows/` 目录层级）
   上传并点击 **Commit changes**。
3. 进入仓库顶部菜单 **Settings** ➡️ 左侧 **Secrets and variables** ➡️ **Actions** ➡️ 点击 **New repository secret**：
   - **Name** 填：`FEISHU_WEBHOOK`
   - **Secret** 填：你的飞书自定义机器人 Webhook 地址
   - 点击 **Add secret**。
4. 点击仓库顶部菜单 **Actions** ➡️ 左侧点 **XAUUSD 15m Feishu Sniper** ➡️ 右侧点 **Run workflow** 测试一次，飞书收到卡片即代表云端 24 小时全自动托管正式生效！
