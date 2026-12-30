# LGTBot自动部署 —— 项目约束

## 群消息里绝不出现未经内容审核的用户输入 (最高优先级)

bot 发回 QQ 群的消息里, **没过内容审核的用户输入一个字都不能有**。上传者起个违规的文件名,
bot 原样复述出去, 违规的是 bot 自己, 会被平台处罚。**已经过了内容审核的信息允许复述。**

### 什么算过了审

2.0 起要**管理员在暂存区复审通过、并且已经上线**才算, 判断统一用 `store.reviewed(record)`。初审是 AI
做的, 会看走眼, 只过了初审不算。之后可以进群的:

- mygame.cc 里的游戏名 —— 用 `record['title']` (`pending.title` 从文件原文取, 读不出来用目录名),
  **不要用 `record['game_name']`**: 那是模型回显, 不一定是文件里原样写的字
- 目录名 (`store.game_of(record)`)。现在的上线消息只报游戏名, 目录名只在 `/download` 的 zip 文件名、
  `/announce` 里出现

**没过审、不能复述的场合**: 上线之前的每一条消息 (收到确认、各种拒收、初审不通过、审核服务异常、
编译测试没过、进了暂存区、复审没过)、force 强制上传 (从头到尾都没审, 上线了也不报)、指令参数里用户新打的字。

### 任何时候都不能进群的

- 文件名、包内成员路径 (违规位置的路径还是模型报的)
- 模型自由发挥的文字: `findings` 的 `reason` 与 `target`、`game_name`、`game_desc`
  (那是模型回显的; mygame.cc 里的简介**原文**过审后可以报, 见下面 `/announce`)
- 昵称 (`username`、绑定人的昵称)
- 报错原文: `str(e)`、`OSError`、下载异常、编译日志 —— 里面常带文件名、路径与链接

**一直可以进群的**: 本插件写死的固定文案与标签 (违规分类名、编译状态名)、数字 (大小、行号、
文件数、退出码)、记录号、管理员在面板写的文字 (目标 key、必需文件清单、@全体 模板、拒绝的原因)、
`<@openid>` 形式的 @。

**网页报告 (`app/report.py`) 与后台 (面板、`data/reviews/` 留档、`records.jsonl`) 不受此限**,
可以照常展示文件名、路径与模型说明 (报告页必须逐字 `html.escape`)。报告页在公网上: 编译时读了游戏和
引擎以外文件的 (沙箱结果 `outside`), 读到的是哪个文件、日志里印了什么都不能写进去。试跑出的图和文字
(`data/trials/`) 还没复审过, 只在后台看, 不进公网上的报告页。

LGTBot 会转发的文字同样算群消息: 计划重启的维护原因会出现在发给玩家的维护提示里,
所以过审的写「新游戏《游戏名》」, 全是没审过的就写固定的「新游戏上线」(`pending._restart_reason`)。

### 现有做法 (新增或修改消息时照着来)

- 发消息统一走 `app/notify.py`: 有事件对象用 `send`, 后台主动发用 `tell`; 说「这次上传」一律用
  `notify.what(record)` (只有类型与大小); 名字要经 `notify.escape` (群消息按 markdown 解析)
- 上线的消息与维护原因已按 `store.reviewed` 分好报不报名字: `pending._live_text`、`pending._restart_reason`
- 上线没成功的原因只写进 `record['note']` 给面板看, 群里不说 (强制上传的也只说去后台看)
- 失败结论 `flow._fail_text(..., reason=...)`: 原因由调用方显式给出固定说法, **不读 `record['error']`** (那是后台明细)
- 压缩包错误 `archive.ArchiveError(detail, public)`: `str(e)` 进记录, `e.public` 进群; 没给 `public` 就是一句笼统的
- `deploy.bad_name`、`bad_game_name` 与 `check_target` 的返回会进群, 不带名字与路径; `prepare`、`rollback` 的只给面板看
- 违规位置 `flow._finding_lines(record, public=True)`: 只点名 `flow._KNOWN_FILES` 与必需文件清单里的固定文件名, 其余写「其他文件」
- `/download` (所有人可用, `app/download.py`): 回复文案同样不复述参数; 发出的 zip 文件名会显示在
  群里的文件卡片上, 由 `download._zip_name` 决定 —— 最近一次上线的记录过了审 (`store.reviewed`)
  或者根本没有上传记录 (上游自带 / 管理员手放, 不是群友打的字) 才用目录名, 其余一律用中性的 `lgtbot_game.zip`
- `/announce` 的 @全体 (`app/announce.py`、`app/templates.py`): 影响全群又撤不回来, 所以**用户写不了
  内容**, 只能从管理员在面板「@全体」页维护的模板里选一个; 填进去的是服务器上 mygame.cc 的游戏名 /
  简介 / 开发者原文与目录名 (`announce._props`)。模板参数 (`templates.PARAMS`) 只能加过了审的东西,
  昵称不行。这里 **force 也算审过** —— force 只有主人能用, 等于人工审核 (只对 `/announce` 如此, 别处
  的 force 仍按没审过处理); 2.0 以前关着审核上传、之后没再审过的 (`announce._unreviewed`) 不行, 全靠
  上传记录认出来, 所以这种记录过了 90 天也不清理 (`store.prune_records`)。带链接、号码的行由
  `announce._AD_RE` 去掉。模板预览图 (`app/preview.py`) 里的字同样算进群; 列自己名下的游戏时
  (`announce._mine`), 没过审的只报个数, 不报目录名

### 改完自查

- 改到任何 `notify.send(...)`、`notify.tell(...)`、`event.reply`、`send_to_group` 的文案时, 逐个确认里面
  每个 `{...}` 的来源, 以及发这条消息时复审过了没有
- 测试 `tests/test_no_echo.py` (测试代码进仓库, 夹具 `tests/fixtures/` 下的真实游戏包不进): 用两种探针 —— 「没审过的」
  (昵称、模型自由发挥的文字、报错原文、成员路径) 任何消息里都不许有; 「上传者起的名字」(文件名、目录名、
  mygame.cc 游戏名) 只许游戏名在复审通过、上线之后出现, 强制上传的一直不许。新增群消息路径时, 在那里补一个用例

## 没复审过的代码不能在服务器上直接运行

编译测试 (`app/sandbox.py`) 只编译、不运行。试跑 (`app/trial.py`) 要运行, 一律关在 `app/jail.py` 的隔离环境里:
机器人的密钥、数据和它在同一台机器上, 初审又会看走眼。

- 每次跑之前先 `Jail.check`, 没通过就不跑。不许加「隔离不了就直接跑」这种退路
- 里面交回来的一样不可信: 名字只当名字、不拿去开文件, 数量和大小有上限 (`jail._untar`), 画图也关在里面
- 真的隔离只有服务器上试得了 (WSL、Docker 开不了, 测试用的是没有隔离的替身): 改了 `jail._PROPS` 或根目录里放的
  东西, 要请管理员在面板「配置」页点「检查试跑环境」
