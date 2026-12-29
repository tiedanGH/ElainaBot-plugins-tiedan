# PR 审核方案（备用，未实现）

> 2026-12-29 讨论定稿。工程量偏大，暂缓；先做插件内的「暂存区 + 人工复审」。
> 这里记录方案本身和已经验证过的事实，代码一行没写。重启这个方案时，先看[动手前要确认](#动手前要确认)。

## 要解决什么

现在 `/upload` 过了 AI 审核就直接落地、编译，新游戏还会自动请求重启。
这个方案在 AI 审核之后加一道**人工核查**，并让核查的人看到游戏实际跑出来的画面。

## 整体流程

1. 群友发 `/upload`，插件照旧做现有的检查（本人发的文件、查重、隐藏文件、`.py`、目录名、必需文件）。
2. 插件把游戏推到审核仓库的一个分支，用 GitHub App 开 PR。同一个游戏还有没处理的 PR 时，更新原来那个。
3. 两件事同时进行：
   - GitHub Actions 编译、跑单元测试、试跑出图；
   - 插件做 AI 审核，结论作为一个检查项显示在 PR 上。
4. 结果回群。没过的给网页报告链接，上传者改完重新上传。
5. 两项都过的，管理员在 GitHub 上看改动和图片，批准并合并，或者关闭 PR。
6. 插件发现已合并，把这一个目录同步到服务器，走现有的落地、编译、回滚和计划重启，结果回群。

`/upload f` 也开 PR，只跳过 AI 审核，由管理员自己合并，这样仓库和服务器不会走岔。这条是建议，没有最后定。

## 审核仓库

设成私有，否则群友还没上线的代码会公开。

```
games/<目录>/…                  服务器上全部游戏的当前版本
engine.txt                      CI 用的引擎提交号，必须与服务器一致
.github/workflows/review.yml    CI
```

初始内容从服务器的 `games/` 导出，不从上游仓库拉：服务器上的游戏有改过的、删掉的和群友新传的，和上游对不上。

### GitHub App

| 权限 | 用途 |
|---|---|
| Contents 读写 | 推分支、取合并后的内容 |
| Pull requests 读写 | 开 PR、查合并状态 |
| Checks 读写 | 写 AI 审核结论 |
| Actions 只读 | 查 CI 结果、取日志 |

- 只装到审核仓库。不给 Workflows 权限，这样它改不了 `.github/workflows/`。
- 私钥放在插件的 `data/`。先用私钥签一个 RS256 的 JWT，再换成一小时有效的安装令牌。签名用 `cryptography`，框架本来就依赖它，插件不用加依赖。
- 用 App 而不是个人令牌：PR 作者不能批准自己的 PR，由 App 提交，管理员才能批准。

### 分支保护

私有仓库要 GitHub Pro 才有。给主分支设：

- 必须经过 PR，至少 1 个批准；
- 必须通过 CI 和 AI 审核两个检查项；
- 有新提交就作废原来的批准，免得看完之后内容又被换掉；
- 不允许绕过。App 有 Contents 写权限，技术上也能合并和直接推主分支，全靠这里拦住。

插件同步前再核对一次：只认管理员账号合并的 PR。

## CI

### 环境

- **引擎锁定服务器用的那个提交**，目前是 `tiedanGH/lgtbot` 的 `temp` 分支 `a86398d`。新旧引擎的游戏接口不通用：旧版的处理函数收 `MsgSenderBase&`，上游新版改成了 `ChildMsgSenderBase&`。实测上游新版的 quixo 放到旧引擎里编不过。服务器换引擎时 CI 要跟着换，并把全部游戏重跑一遍。
- **在 `ubuntu:22.04` 容器里跑**，与服务器的系统和编译器一致。不要用 `runs-on: ubuntu-22.04`，它 2027-04-17 下线，从 3 月 23 日起会有几次临时停用。
- 依赖包参考 `LGTBot_ElainaBot/.github/workflows/prebuilt.yml`，另加 `libgtest-dev`（单元测试）和 `fonts-noto-cjk`（中文字体，缺了出图全是方块）。`WITH_CORE=OFF` 时应该不需要 protobuf，这一点没单独验证。

### 编译和试跑

只编这一个游戏，不做全量编译。`lgtbot/` 是引擎（含子模块），`lgtbot/games/` 只留 `CMakeLists.txt` 和这次的游戏目录。
外层的 `CMakeLists.txt` 与 LGTBot_ElainaBot 保持同样的 C++ 标准和指令前缀：

```cmake
cmake_minimum_required(VERSION 3.15)
project(review-ci LANGUAGES CXX C)
set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
add_compile_definitions(META_COMMAND_SIGN="/")
add_subdirectory(lgtbot)
```

下面的步骤在本机 WSL 上用服务器同款引擎跑通过（`G` 是游戏目录名）：

```bash
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release -DWITH_TEST=ON -DWITH_GAMES=ON \
    -DWITH_CORE=OFF -DWITH_TOOLS=OFF -DWITH_GLOG=OFF -DWITH_SQLITE=ON
cmake --build build -j "$(nproc)" --target markdown2image
cmake --build build -j "$(nproc)" --target "$G" --target "make_output_dir_$G" --target "resource_dir_$G"
cmake --build build -j "$(nproc)" --target "test_game_$G" --target "run_game_$G"

cd build                                  # 出图程序按「当前目录/markdown2image」查找
export QT_QPA_PLATFORM=offscreen LC_ALL=C.UTF-8
"./test_game_$G" --resource_dir "$PWD/plugins/$G/resource"
"./run_game_$G" --resource_dir "$PWD/plugins/$G/resource" --gen_image --image_dir "$OUT/img" --repeat=1
```

`run_game_<游戏>` 是引擎自带的，让电脑玩家自动打完一局，文字打到标准输出，图片存成 PNG。要注意：

- 不支持单机模式的游戏默认会跳过，给个 `--player=人数` 多半就能跑（如 long_night）。
- 个别游戏的电脑玩家打不完一局（如 love_letter、rogue_pasture），不算失败，注明没有试跑图就行。
- 试跑能看出崩溃和画面问题，看不出规则写错。试跑时计时器不走，也测不到超时。
- 每局都是随机的，新旧两版的图没法逐张对比。

### 展示

**PR 里只放图片，文字输出看 CI 日志。**

- 图片放在一条评论里：开头和结尾几张直接显示，其余折叠。图特别多的只挑一部分，全部图片作为 CI 产物供下载。
- 图片先推到仓库的单独分支（如 `previews`），评论里用 `../blob/previews/<路径>?raw=true` 引用，对仓库有读权限的人能看到。GitHub CLI 的 `--attach` 传图只写明支持个人登录和经典个人令牌，没提 App。
- 日志里试跑输出单独分一组，并用 `::stop-commands::<随机串>` 包住，免得游戏打印的内容被当成 Actions 指令。日志默认保留 90 天。
- 上传者看不到 PR 和 CI 日志，编译报错和试跑崩溃仍然写进网页报告。

### 两个任务分开

| 任务 | 运行上传者的代码 | 权限 |
|---|---|---|
| 编译和试跑 | 会 | 只读代码，没有任何密钥，限时 20 分钟 |
| 发图 | 不会 | 可写仓库和 PR；只收 PNG，限制张数和大小，文件名自己重起 |

AI 审核留在插件这边做，模型密钥不进 GitHub。插件只往 `games/<目录>/` 写，一个 PR 只改一个游戏。

## 插件要改什么

- **沿用**：`archive.py`、`quoted.py`、`review.py`、`deploy.py`、`compile.py`、`report.py`、`store.py`。
- **重写**：`flow.py`。现在从收文件到编译回报是一个后台任务，插件一重载就断，而且同时只处理一个。改后每个 PR 的进度要存盘，重启后接着走。
- **新增**：GitHub 客户端，负责换令牌、推分支、开 PR、写检查项、查状态。

每个 PR 的进度：

| 状态 | 什么时候 | 接下来 |
|---|---|---|
| 检查中 | 刚开 PR，或内容有更新 | 等 CI 和 AI 审核 |
| 未通过 | 任一项没过 | 群里给报告链接，等重新上传 |
| 待核查 | 两项都过 | 等管理员 |
| 已合并 | 管理员合并了 | 同步到服务器 |
| 已上线 | 服务器编译成功 | 群里通知，新游戏请求计划重启 |
| 上线失败 | 服务器编译没过 | 自动回滚，通知管理员 |
| 已关闭 | 管理员关了 PR | 群里通知 |

### 和 GitHub 通信

- 推代码用 `git push`（令牌走 HTTPS），不逐个文件调接口：接口建议每分钟不超过 80 次、每小时不超过 500 次写入，而有的游戏有三百多个文件。
- 查进度用轮询，每分钟一次。GitHub 的推送（webhook）失败了不会自动重发，插件重载时正好会漏。
- 国内服务器直连 GitHub 一次请求可能要好几秒：全部放后台，超时给到 30 秒，失败重试。
- 带令牌的请求不能走公共加速镜像，否则凭据会经过对方。

### 群消息

- QQ 群消息 60 分钟内可被动回复 5 次，CI 结果来得及。管理员核查后的通知走主动消息，每群每天上限 1000 条，群里要允许主动消息。
- 试跑的文字和图片没过审，不能进群，只给报告链接（规则见插件目录的 `CLAUDE.md`）。

### 合并后同步

1. 取合并后的那一个目录。
2. 核对服务器上的这个目录是不是仓库里合并前的版本。不是就停下，通知管理员。
3. 走现有的落地、编译，编不过照旧回滚。

以仓库为准。上游更新和手动修改也会动服务器的 `games/`，改过之后要补进仓库，不然第 2 步会拦下来。

## 分三步做

1. 建仓库，导入服务器现有的游戏，跑通 CI。不动插件，`/upload` 照常用。
2. 插件改成自动开 PR，结果回群。
3. 合并后同步到服务器，停掉直接落地。

## 动手前要确认

- 服务器引擎现在是哪个提交。引擎如果有没提交的本地改动，先整理进 `temp` 分支。
- `/upload f` 走不走 PR。
- [参考](#参考)里 GitHub 和 QQ 的规则有没有变。

## 实测数据

2026-12-29，本机 WSL（Ubuntu 22.04、g++ 11.4.0）。

| 项目 | 结果 |
|---|---|
| 服务器同款引擎，只编 quixo，4 个并行 | 配置 8 秒，出图程序 9 秒，游戏 16 秒，测试和试跑程序 44 秒，试跑 12 秒，共 89 秒 |
| 单个编译进程的内存峰值 | 约 500–630 MB |
| 新版引擎 77 个游戏自动试跑 | 74 个直接跑完 |
| 一局的图片 | 中位数 29 张，11 个游戏超过 100 张，最多 300 张 |
| 一局的文字 | 中位数约 11 KB，最多约 103 KB |
| LGTBot_ElainaBot 现有 CI 全量编译（带测试） | 28–45 分钟 |

私有仓库的机器是 2 核，再加上装依赖，估计每个 PR 3–5 分钟。GitHub Pro 每月赠送的额度按 2 核单价折算约 3000 分钟。

## 参考

- [各套餐的功能（私有仓库的分支保护要 Pro）](https://docs.github.com/en/get-started/learning-about-github/githubs-plans)
- [分支保护的各项设置](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/about-protected-branches)
- [PR 作者不能批准自己的 PR](https://docs.github.com/en/pull-requests/collaborating-with-pull-requests/reviewing-changes-in-pull-requests/approving-a-pull-request-with-required-reviews)
- [用 App 令牌开的 PR 会正常触发工作流](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/trigger-a-workflow)
- [App 各接口需要的权限](https://docs.github.com/en/rest/authentication/permissions-required-for-github-apps)
- [接口频率限制](https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api)
- [推送失败不自动重发](https://docs.github.com/en/webhooks/using-webhooks/handling-failed-webhook-deliveries)
- [私有仓库里引用图片](https://docs.github.com/en/get-started/writing-on-github/getting-started-with-writing-and-formatting-on-github/basic-writing-and-formatting-syntax)
- [GitHub CLI 传图支持的令牌](https://github.blog/changelog/2026-09-01-github-cli-media-in-issues-pull-requests-and-comments)
- [工作流指令（分组、stop-commands）](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-commands)
- [ubuntu-22.04 运行环境下线公告](https://github.com/actions/runner-images/issues/14254)
- [QQ 消息的有效期与频率限制](https://bot.q.qq.com/wiki/develop/api-v2/server-inter/message/overview.html)（要用浏览器打开）
