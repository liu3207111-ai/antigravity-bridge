# Antigravity Feishu Bridge

> **免责声明 (Disclaimer)**
>
> 1. 本项目为第三方开源爱好者开发的**非官方**互操作工具，与 Google DeepMind 或飞书（Feishu/Lark）官方无任何商业或官方关联。
> 2. 本项目通过 Chrome DevTools Protocol (CDP) 读取并操作本地客户端的 DOM 元素以实现消息桥接。因此，未来 Antigravity 的界面更新可能会导致本脚本失效。
> 3. 开发者不对本工具的稳定性、安全性作任何绝对担保。请合理、合规使用，切勿用于恶意批量调用或违反相关平台服务条款（ToS）的行为。

用于将飞书消息桥接到本地 Antigravity 聊天面板的底层脚本。它能够让你在手机或远程飞书端，通过消息与本地正在运行的 Antigravity 智能体进行交互。

## 快速开始

1. 克隆本项目并在本地安装依赖: `pip install -r requirements.txt`
2. 复制 `config.example.json` 并重命名为 `config.json`。
3. 在 `config.json` 中填入你的飞书机器人凭证（`app_id` 和 `app_secret`）。
4. **通过命令行或快捷方式参数启动 Antigravity 桌面端，必须开启 CDP 调试监听模式**：
   ```bash
   Antigravity.exe --remote-debugging-port=7800 --remote-allow-origins=*
   ```
5. 运行 `python bridge.py`。

## 核心机制
- 监听飞书 Webhook 接收消息。
- 通过 CDP 协议连接本地浏览器的 Chrome DevTools。
- 逆向解析 React DOM，读取屏幕消息并转发 AI 回复。

## 技术细节与故障排查记录

### 故障排查：双重发送 Bug
**现象**：飞书发送一条消息，面板和后台会收到两条。
**原因**：在使用 JavaScript DOM 模拟事件（`btn.click()` 或 `dispatchEvent(new KeyboardEvent)`）时，前端 React 框架的合成事件机制会导致一次模拟按键触发两次表单提交。
**修复方案**：已废弃所有 JS DOM 模拟提交，改为使用底层的 CDP 物理级按键模拟（`Input.insertText` 和 `Input.dispatchKeyEvent`），绕过前端 DOM 事件监听，彻底解决了重复提交问题。

### 故障排查：移动端富文本（Markdown）渲染失效
**现象**：桌面端 Antigravity 回复的加粗、列表等 Markdown 格式，在飞书手机端全部变为纯文本，且会错误夹带系统 CSS 样式（如 `alert.css`）和运行时间戳（如 `运行了18秒`）。
**原因**：
1. 飞书卡片类型：原有下发接口使用了 JSON 1.0 标准，部分手机端不支持渲染。
2. 文本抓取损耗：`bridge.py` 抓取屏幕文本时依赖浏览器的 `innerText` API。`innerText` 会自动丢弃所有 HTML 结构（如 `<strong>` 标签和 `<ol>` 序号），且会盲目抓取隐藏的 `<style>` 样式表和工具调用日志。
**修复方案**：
1. **下发协议升级**：将飞书发送卡片类型升级为 JSON 2.0 规范，保证跨平台 Markdown 渲染统一。
2. **抓取器重构**：废弃 `innerText`，在注入的 `CAPTURE_CHAT_JS` 中手写 HTML-to-Markdown 逆向解析器。递归遍历 DOM，自动屏蔽 `<style>`、`<script>`、`<svg>` 等无用标签，并通过正则表达式剔除结尾的系统时间戳，精准还原 `**加粗**` 与 `1. 2.` 等列表样式。
