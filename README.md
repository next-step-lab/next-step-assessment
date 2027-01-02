# Next-Step 预测型多维智力测评

> 预测下一步，测出广义智能 —— Material 3 Expressive 风格的单文件网页测评。

**在线体验：** <https://next-step-lab.github.io/next-step-assessment/>

<!-- repo-metrics:start -->
<p align="center">
  <a href="https://github.com/next-step-lab/next-step-assessment/releases">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="metrics/downloads-dark.svg">
      <source media="(prefers-color-scheme: light)" srcset="metrics/downloads-light.svg">
      <img alt="Release 附件下载量：共 0 次；尚未发布 Release" src="metrics/downloads-light.svg" height="32">
    </picture>
  </a>
</p>

<p align="center">
  <a href="https://github.com/next-step-lab/next-step-assessment/stargazers">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="metrics/star-history-dark.svg">
      <source media="(prefers-color-scheme: light)" srcset="metrics/star-history-light.svg">
      <img alt="next-step-lab/next-step-assessment 的 Star 增长曲线：当前 1 个 Star，更新于 2027-01-02" src="metrics/star-history-light.svg" width="100%">
    </picture>
  </a>
</p>

<p align="center"><sub>Release 附件下载量与 Star 增长曲线由 GitHub Actions 自动拉取更新 · 更新于 2027-01-02 · <a href="https://github.com/next-step-lab/next-step-assessment/releases">Releases</a> · <a href="https://github.com/next-step-lab/next-step-assessment/stargazers">Stargazers</a></sub></p>
<!-- repo-metrics:end -->

## 功能

- **11 个预测大方向 / 44 个细分题组 / 220 道精选预测题**
- **4 种测评模式**
  - 经典图形矩阵 + 机械 + MIDI 测评（15 题）
  - 11 维全谱系综合测评（22 题，生成 11 维雷达图）
  - 单维度专项测评（20 题）
  - 全库极限挑战（220 题）
- 题型覆盖瑞文 3×3 图形矩阵、班尼特机械图、符号语言解码、MIDI 钢琴续写等
- 交卷后即时评分，提供多维能力条形图、雷达图与逐题复盘
- 220 题全库浏览、分类筛选与关键词搜索
- 明 / 暗主题切换；响应式布局适配桌面与手机
- 纯前端、零构建、无后端；除 Google Fonts 外无外部依赖（字体加载失败时使用系统字体回退）

## 本地运行

下载 [`index.html`](index.html) 后直接用浏览器打开即可，无需安装依赖或启动服务器。

## 部署

仓库通过 GitHub Pages 发布：`main` 分支根目录下的 `index.html` 即为站点首页。

## 说明

测评在浏览器本地完成，页面不会上传作答数据；仅主题偏好会写入 `localStorage`。
