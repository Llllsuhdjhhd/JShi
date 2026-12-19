# 按启动参数选择记忆模块

JShi 通过原有 MemoryBackendPort 调用记忆模块。启动参数只选择实现与配置，不改变主认知接口。
在 JShi 目录运行：

```powershell
.\jshi.cmd memory-modules
.\jshi.cmd vision stone --memory-module dual
.\jshi.cmd vision stone --memory-module legacy
.\jshi.cmd vision stone --memory-module inprocess
```

先正常退出已运行的 JShi，再执行另一条启动命令。这是启动时选择，不是运行中热切换。
原有 ASR、TTS 等参数照常追加；`--memory-module` 也可放在子命令前。

默认读取所选档案下的 `memory-modules.json`。旧档需显式选择，见[档案和运行用途](启动指南.md#档案和运行用途)。下表是旧版 `.jshi` 注册表的示例，新建档案默认使用进程内记忆。

| 名称 | 实现 | 独立数据目录（相对 `.jshi`） |
|---|---|---|
| dual | JShi_memory_old_days：长期 L1 + 原生 Mem0 并行；L0 可回查 | rems-dual-20261117 |
| legacy | 原 JShi_memory 与原配置 | rems |
| inprocess | JShi 自带简单记忆 | memory-inprocess |

`dual` 内部的长期库与 Mem0 近期库也彼此独立。选择 `dual` 仍然同时检索两库，不会变成二选一。
`inprocess` 是简单后端，首次使用会按未消费进度回放，不代表预先拥有另外两个库的数据。

参数优先于 `JSHI_MEMORY_MODULE` 环境变量，再优先于 JSON 的 `default`。
没有配置文件且没有指定模块时，兼容原来的 `JSHI_MEMORY_BACKEND` 等环境变量。
可通过 `--memory-modules-file <路径>` 指定别的注册表；相对代码与数据路径均以该 JSON 所在目录为基准。
模块内 `settings` 仅接受 `REMS_` 配置，JShi 的模型凭据仍使用已有环境配置。

## 同一经历重复投递

`dual` 两路可能分别成功或失败。Mem0 以主体和段号查找已写入的经历。JShi 在追加现场认识和视觉描述前记录正文长度，支持该字段的 `JShi_memory_old_days` 可以区分正文与附注。重投时仅附注变化且身份、时间和来源相符，保留首次记录。正文有改动仍需明确更正。

双路报错后，长期事件可能已经封存。恢复前需逐段核对源句和未闭合缓冲，避免整批重放。参见[本机 2026 年 12 月的 Mem0 补写与验证](记忆模块补写-20261219.md)。

## 切换与数据进度

每个库的 `storage_id` 和 `generation` 共同决定投递进度键。档案清单和库目录下的 `.jshi-store.json` 必须匹配。旧版按路径计算的键只在原档中精确匹配后转换，遇到冲突停止启动。先在原路径登记，再用档案工具移机，换目录可保留原进度。不同模块的目录不能相同或相互包含，同一档案只允许一个写入实例。

正式档确需使用独立外置记忆时，在子命令前加 `--allow-external-memory`。试用、测试、回放及测评不能共用外置库。当前移交仅支持档案内已登记的库。近期记忆也须在对应库目录内，缺件会阻止移交。副本保留相对数据路径，去掉凭据和本机代码目录。恢复 REMS 时，先在新档注册表按版本重新填写 `source_root`，在本机配置必要的服务凭据。

配置中的 `bootstrap_cursor` 只在该进度身份首次初始化时生效：

- 不配置：从 0 开始，回放仍保留的历史经历。
- 非负整数，或 `{ "主体ID": 序号 }`：用于已核实的既有库，未列出的主体从 0 开始。
- `"current"`：继承切换前的共享记忆游标；只能用于已完成相应数据导入的库。

初始化后，配置中的种子不会覆盖已保存的独立进度。台账裁剪同时考虑已登记模块的游标，因此暂未启用的旧模块可能让原始台账保留更久。
切换参数不会复制、删除或合并两个模块的数据库。

新增 REMS 兼容模块可参照 `memory-modules.example.json`，配置独立 `source_root`、`data_dir` 与参数。
不同协议的模块需要先实现 JShi 后端适配器；不能仅填一个名称便自动兼容。
启动环境由 `JSHI_PYTHON` 或本机 `.jshi/python-path.txt` 选择，必须具备所选模块的依赖。

## 登记已重建的独立库

先停写，核对新库已经接管到哪个经历序号。下列命令默认只预览，确认后加 `--apply`。它只登记新代际，不重建内容，也不覆盖原库。

```text
python -m jshi.data register-rebuilt ROOT MODULE --data-dir PATH --seed N [--apply]
```

`ROOT` 是已登记的档案根，`MODULE` 是模块名，未命名的独立库用 `@default`。`PATH` 相对档案根解析，须为档案内已建好的另一份独立库。`N` 是新库已核实的非负接管序号，不能超过原库进度。遇到序号缺失或未结投递会停止登记。登记后将该模块的 `data_dir` 指向新位置，再启动核对。与 `subject.sqlite3` 共库的进程内记忆不支持此操作。
