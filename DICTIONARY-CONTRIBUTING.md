# 提交个人词库

1. 打开「虚幻翻译插件 → 词典与覆盖 → 提交个人词库到共享库」。
2. 打开「本地审阅.txt」核对可提交的译文。插件会区分本地新增、可提交和来源待核实。待核实项只列出原文件的词条序号，不进入 ZIP。路径、疑似密钥、空译文和重复项会单独统计，个人文件保持原样。
3. 确认可以公开分享后，登录自己的 GitHub 账号，把生成的 `XH-dictionary-*.zip` 拖入已填好的投稿页面，勾选同意并提交。
4. 机器人再次校验、去重，生成词库审核 PR。维护者审核合并并发布共享词库后，其他用户可以用管理器更新。

与共享词库完全相同的译文不会重复收录；同一原文和作用域出现不同译文时保留原有共享译文，交由维护者判断。不同命名空间、键名、模块的词条分别处理。未登记的新引擎词条需要维护者更新可信来源目录后再投稿。

投稿包会在 GitHub 公开。它只包含待分享的英文、中文及必要的词条作用域，不包含 API 设置、本机绝对路径、工程资源或账号信息。自动过滤无法判断全部业务含义，提交前仍请查看报告与待分享 CSV；无权公开的内容不要提交。

如果机器人暂时无法创建 PR，页面会明确说明“尚未并入共享词库”，运行附件中保留通过校验的审核数据，维护者可手工接入。投稿失败不会影响本机词典。

# 维护者部署

以下步骤仅适用于 `Yck0701/XHNodeChinese-new` 发布仓库。不要将客户端生成的白名单放入仓库。

1. 用维护者确认的共享发布包中的 `User.csv`、`LongText.csv` 作为基线；用受信任的官方引擎本地化目录生成来源白名单。可在开发工作区运行：

   ```powershell
   python cloud-intake/prepare_dictionary_intake.py --output-root output/dictionary-intake-stage --terms output/XHPluginManager/shared/User.csv --long-texts output/XHPluginManager/shared/LongText.csv --engine "D:/Epic/UE_5.8"
   ```

   `--engine` 支持安装根目录与内部的 `Engine` 目录，会自动识别；缺少英文引擎本地化数据时明确报错，不会静默生成空目录。可以重复提供 `--engine`，合并多个支持版本；也可提供维护者预先生成的 `--catalogue 引擎目录.json`。重建时会保留插件已发布和维护者目录中原有的来源与作用域哈希。新增动态标签需在受信任的引擎资源中逐条核对，禁止从个人词库或工程缓存生成授权名单。发布之前，将生成的 `catalog/dictionary-sources.json` 同步到插件 `Content/Python/xh_node_chinese/dictionary-sources.json`，检查两份文件的 SHA-256 一致。脚本不会登录、上传或读取安装工程的个人词典。

2. 将准备好的文件提交到发布仓库默认分支：

   | 路径 | 用途 |
   | --- | --- |
   | `.github/intake/dictionary_share.py` | 与插件一致的数据校验协议 |
   | `.github/intake/dictionary_intake.py` | Issue 校验、去重及审核 PR |
   | `.github/intake/dictionary_publish.py` | 受保护的共享包发布 |
   | `.github/intake/test_dictionary_intake.py` | 离线回归测试 |
   | `.github/workflows/dictionary-intake.yml` | 投稿入口 |
   | `.github/workflows/dictionary-publish.yml` | 维护者发布入口 |
   | `catalog/dictionary-sources.json` | 仅含可信原文/作用域的 SHA-256 |
   | `catalog/shared-dictionaries/User.csv`、`LongText.csv` | 维护者审核基线 |
   | `DICTIONARY-CONTRIBUTING.md` | 使用与维护说明 |

3. 在仓库 Actions 设置中允许 GitHub Actions 创建拉取请求。投稿 workflow 需要本仓库的 `contents:write`、`issues:write` 和 `pull-requests:write`，不需要用户提供仓库写入密钥。它始终运行默认分支的受信任脚本，不检出投稿分支，也不执行附件中的任何内容。

4. 先验证投稿流程。默认仅创建 PR，不直接改正式共享词库；每个已合并投稿在 `catalog/dictionary-submissions/<UUID>.json` 中保存。相同 ID、不同内容不可覆盖；同一投稿重试复用现有分支和 PR。PR 中只保存新增的无冲突数据；未通过校验的原始附件不进入构建。

## 发布审核后的共享词库

`Publish shared dictionaries` 默认禁用，并且不会由用户 Issue 自动触发。

启用前，为仓库创建 `shared-dictionary-release` Environment，并配置维护者审批。将所有正式 Release 发布流程统一使用 `xh-release-publisher` 并发组；运行该流程期间暂停本地/外部手动发布脚本。确认后设置仓库变量 `XH_DICTIONARY_PUBLISH_ENABLED=true`、`XH_RELEASE_LOCK_CONFIRMED=true`。如果尚未统一发布锁，保持禁用。

审核合并投稿后，维护者运行发布 workflow。它会：

- 下载当时最新的正式清单和共享包，核对 SHA-256；以已发布译文为准再次合并、去重，重复运行没有新增时不发布。
- 发布仅包含 `User.csv`、`LongText.csv`、汇总报告的共享 ZIP。保持清单中的管理器、源码和全部引擎插件包信息，旧下载链接固定到原 Release。
- 先上传私有草稿，再检查最新 Release 是否变化；发生变化就停止，保留草稿，重跑时使用较新的清单。已有不同内容的附件绝不覆盖。
- 检查通过后将共享更新发布为 latest，让现有管理器收到词库更新。

GitHub 没有“比较并原子更新 latest”接口，最后一次检查不能阻止外部脚本恰好同时发布。共同并发锁和暂停外部手动发布是启用该流程的前提，不应把发布变量直接长期打开而忽略这一点。失败的私有草稿可由维护者检查后删除，不影响现有正式包。

本地测试（无网络、无真实个人词典）：

```powershell
python -m unittest discover -s cloud-intake -p "test_dictionary*.py" -v
```

部署后对应命令为 `python3 -m unittest discover -s .github/intake -p 'test_dictionary*.py' -v`。
