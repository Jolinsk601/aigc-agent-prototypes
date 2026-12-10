# portal · AIGC 营销中台入口

把三个服务串成一个入口，顶部导航四个页面：

| 页面 | 内容 |
|---|---|
| 生成 | 上方汇总两条线提过来的任务（礼物建议卡任务、营销裂变作业），下方嵌入礼物生产 Agent 的提需、出图、审核 |
| 素材库 | 只读汇总礼物线 `/api/gifts` 和营销素材线 `/api/assets`，按类型、业务场景（秀场直播 / 语聊房）、状态筛选；不另建数据库 |

这是 `feat/domestic-cn` 分支。`main` 仍是中东版（沙特 / 阿联酋）。这里的业务场景编码是 SHOW、VOICE，界面写成秀场直播、语聊房，和礼物线、营销线用的是同一套。
| 礼物线 | 嵌入 giftops-mvp |
| 营销素材线 | 嵌入 adloop-mvp |

只用 Python 标准库。推荐在仓库根目录用 `./run_all.sh` 一起启动；单独启动：

```bash
PORTAL_PORT=8796 \
GIFT_AGENT_URL=http://127.0.0.1:8795 \
GIFTOPS_URL=http://127.0.0.1:8794 \
ADLOOP_URL=http://127.0.0.1:8797 \
python3 server.py
```

后台读数据用上面三个地址。如果要从别的机器访问（比如经过转发），可另设 `PUBLIC_GIFT_AGENT_URL`、`PUBLIC_GIFTOPS_URL`、`PUBLIC_ADLOOP_URL`，作为页面里嵌入的地址；不设就和后台地址相同。
