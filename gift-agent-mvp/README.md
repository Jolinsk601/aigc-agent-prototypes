# 礼物生产 Agent 原型（国内秀场直播 + 语聊房）

> `feat/domestic-cn` 分支。规划和自检按国内直播、语聊礼物来：可以是国风、机甲、座驾、告白，不要国旗、宗教、政治、低俗或未成年人不当内容。`main` 仍是中东版。截图未换，仍是原来的界面。

运营一句话提需，Agent 自己走完 规划 → 选模型 → 并行出多版 → 规格化 → 自检 → 建礼物 → 流转复审 → 定时上架。
人工只保留三个节点：**选稿、设计复审、确认上架时间**（超预算时多一次确认）。

![界面](docs/screenshot.png)

## 启动

```bash
pip3 install pillow                 # 唯一的第三方依赖
export DEEPSEEK_API_KEY=你的密钥      # 规划、矢量出图、视觉质检都用它
python3 server.py                   # 打开 http://localhost:8790
```

- 需要 macOS：矢量图转 PNG 用系统自带的 `sips`，不可用时退到本机 Chrome 无头模式。
- 不想用环境变量，可以建一个 `config.local.json`（已在 `.gitignore` 里，不会上传）：`{"llm": {"key_file": "密钥文件路径"}}`。
- 端口在 `config.json` 的 `port` 改，或运行时传参：`python3 server.py 9000`。

## 流程和对应代码

| 环节 | 谁做 | 代码 |
|---|---|---|
| 理解需求、定华丽度、出 4 个创意方向、给每版选模型、起礼物名、建议上架时间 | Agent（DeepSeek） | `agent.py` `run_planning` |
| 成本检查：本轮预估超过预算就停下等确认 | 规则 | `cost_gate` |
| 并行生成 4 版；某个模型失败按顺序换下一个，全失败出占位图 | 执行器 | `run_generation` / `_gen_one` |
| 规格化：绿幕抠图（真实出图模型）、裁到主体、居中、512×512 透明 PNG | 规则 | `imaging.py` |
| 自检：视觉模型看图打分（不符需求、残缺、遮挡、畸形、文字水印、辨识度）+ 规则（背景纯度、贴边、主体大小）；没过的带着问题自动重出一次 | Agent + 规则 | `_qc_one` |
| ① 选稿：选一版，或写意见重出一轮（Agent 按意见重新规划） | 运营 | `pick` / `redo` |
| 在礼物库创建礼物（测试环境）+ 测试环境自检（尺寸、透明通道、体积、礼物名） | 执行器 | `run_create_gift` |
| ② 设计复审：通过 / 驳回（驳回回到选稿） | 设计 | `review` |
| ③ 确认上架时间：默认填 Agent 的建议 | 运营 | `schedule` |
| 到点自动上架，统计提需到上架时长、人工介入次数、选稿一次通过、花费 | 定时器 | `_scheduler` |

为什么这样分：需要模型判断的只有创意规划、模型选择和结果自检；建礼物、流转、定时上架是确定流程，用普通代码做，结果可预期。

![执行过程：设计驳回后重出一轮，再选稿、复审、定时上架](docs/timeline.png)

## 出图模型

在 `config.json` 的 `models` 里配置，Agent 只在“可用”的模型里挑。

- **DeepSeek 矢量绘制**（默认可用）：让大模型直接画 SVG 再转 PNG。免费、能并行、背景天然透明；只适合扁平卡通风，单张 40–60 秒。
- **即梦 Seedream / OpenAI GPT Image**：设置 `ARK_API_KEY` 或 `OPENAI_API_KEY` 后重启即自动启用，出纯绿底图再抠成透明。接口代码已写好，**没有用真实密钥测过**；价格是示例值。
- **Pollinations**：免费公开服务，每 45 秒只给 1 张且带水印，默认关闭。
- **占位图**：所有模型都失败时兜底，不算可用稿。

## 给其他项目调用：`layer_api.py`

单独出一层图的命令行接口，adloop-mvp 的裂变工坊就是这样调用的（各自独立进程，互不影响）：

```bash
echo '{"mode":"scene","prompt":"Ramadan palace at night","out_base":"/tmp/scene"}' | python3 layer_api.py
```

- `mode`：`subject` 出透明主体层；`scene` 出铺满画面的背景层（不画主体、不画文字）。
- 可选 `size`（默认 1024）、`fix_hint`（修改要求）、`model`（指定模型）。
- 先用第一个可用模型试 2 次，再换其他可用模型；全部失败返回 `ok:false`，不出占位图。
- 输出一行 JSON：`ok`、`path`、`model_label`、`secs`、`price_yuan`、`attempts`。

## 没有做的

- 只出静态礼物图，没有动效（要接视频模型）。
- 礼物库、测试环境、上架都是模拟的（`data/gifts.json`），没有连真实的直播后台。
- 没有登录和权限，只在本机 127.0.0.1 上监听。

## 数据

- `data/tasks/<任务>.json`：每个任务的完整状态和执行过程，重启服务不丢；执行中被打断的任务可在页面点“继续”。
- `data/files/<任务>/`：每次生成的原图、SVG、规格化后的 PNG。
- `data/gifts.json`：模拟礼物库。
