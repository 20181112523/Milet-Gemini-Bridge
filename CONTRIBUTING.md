# Contributing to Gemini Bridge / 贡献指南与 PR 准入红线

感谢你对 **Gemini Bridge** 的关注！为了保证项目长期稳定、低维护成本、对普通用户开箱即用，所有 Pull Request 必须遵守以下范围边界与准入红线。

---

## 一、核心维护范围（In Scope）

本项目聚焦于以下核心能力：
1. **本地 MCP 工具与权限审批控制面**（`backend/gemini_bridge/`）：文件读写、搜索、命令执行、审批流与安全边界。
2. **统一单实例后台与公网通道**：内置固定中转（`relay/` + `relay_client.py`）与隧道管理，浏览器与桌面端共用同一后台实例。
3. **浏览器扩展（Chrome / Edge / Firefox）**（`extension/`）：面向 Gemini 网页端的稳定、极简交互体验。

---

## 二、PR 准入红线（Hard Boundaries）

以下类型的 PR **默认不予合并**：

1. **未经 Issue 对齐的大体量功能 PR**
   - 新增功能或跨模块重构，请**先开 Issue 说明痛点与极简方案**，确认符合方向后再提交代码。不要直接丢进来几千行未讨论的 PR。
2. **强耦合第三方客户端内部 UI 或系统私有合成器的外挂功能**
   - 例如：针对闭源桌面客户端的跨进程 UI Automation 抓取、窗口 Hook、透明合成层黑科技、自绘系统任务栏等。
   - 现有的 Windows 桌面客户端外挂灵动岛已降级为**默认关闭的实验性功能（Experimental）**，仅接受最小化崩溃修复，不再扩大功能范围。
3. **增加普通用户上手复杂度的改动**
   - 任何新功能都应减少（而非增加）用户的配置步骤；禁止在面向普通用户的引导卡片中堆砌命令行教程或底层协议黑话。
4. **拆分运行入口或引入多套并存的服务模式**
   - Windows 下保持单一托管后台入口，不引入会互相抢占锁文件或状态目录的平行模式。
5. **未通过现有测试或破坏安全边界的改动**
   - 提交前请确保前后端自动化测试全部通过，且不绕过工作区路径校验、审批机制或高危操作确认。

---

## English Summary

To keep **Gemini Bridge** reliable and maintainable:
- **In scope**: Local MCP tools & approval control plane, single-instance backend + fixed relay/tunnel, and the browser extension for Gemini Web.
- **Out of scope / PR Red Lines**:
  1. **Open an Issue first** before submitting large features or refactors.
  2. **No brittle third-party desktop UI overlays / OS compositor hacks** (the existing Windows desktop floating island is **experimental and off by default**; only minimal crash fixes are accepted).
  3. **Simplify onboarding** — do not add CLI walls or extra manual steps to the default user flow.
  4. **Keep one unified backend instance** — no parallel entrypoints that fight over locks or state.
  5. **Keep all tests passing** (`node extension/test_frontend.mjs` and Python unit tests) and preserve all security boundaries.
