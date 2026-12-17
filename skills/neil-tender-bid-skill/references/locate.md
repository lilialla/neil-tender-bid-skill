# 先找到做过的材料

续办先用 `resume` 看分项已用的文件及上游证明。已有准确路径、哈希和页表位置时直接回看。确实缺位置或原路径已失效时，在获准范围内依次查本次成果、已归档来件和可复用的历史材料。优先找原表、已核证件和可编辑稿，核清适用范围后再动手补缺。

## 从文件名查起

在 Skill 目录运行。把示例变量换成本次已有的准确路径，去掉不存在或未获授权的来源。

```bash
python3 scripts/tender.py resume --project "$WORK"
python3 scripts/tender.py locate --source "$CURRENT" --source "$WORK/intake" \
  --source "$APPROVED_LIBRARY" --query "执业证" --query "资质证明"
```

- 每个 `--source` 指向单个文件或递归目录，按给定顺序列出候选。只查文件名，命中后计算 SHA-256。文件名未命中的普通文件不参与此次去重。每个 `--query` 是独立关键词，任一命中即列出，英文字母忽略大小写。
- 直接指定 [收件归档](intake.md) 的 `intake` 目录时，使用清单里的原来件名，列出批次和包内位置，核对候选归档对象的哈希。只选 `objects` 目录只能看到哈希文件名。普通 ZIP 不展开，必要时另按收件流程处理。
- `candidates` 以文件内容去重。每个候选的 `path` 和 `sha256` 指向首个命中的实物版本，`origins` 保留匹配来源，`source` 从 1 起对应输入顺序。相同字节只核一份，重复件不累计业绩。若 `name_conflicts` 有同名异版，按主体、日期、有效期、签章及采用记录比对。排序、文件名和修改时间都不能证明哪个版本适用。

## 找原表和证明页

先缩小到有关历史标书、证明或资料目录，再加 `--content` 同时查正文。下面的关键词和表号都是示例。

```bash
python3 scripts/tender.py locate --source "$PRECEDENT" --source "$PROOF" \
  --query "项目组成员" --query "执业年限" --content
python3 scripts/tender.py word --source "$PRECEDENT"
python3 scripts/tender.py word --source "$PRECEDENT" --table 2 --expect "$SHA256" --out "$NEW_DOCX"
```

取表前用命中的实际 DOCX 路径、`hits` 中的表号和候选哈希替换示例。核对表头与当前采购表式，确认获准复用后另存工作副本。原件已变时重查。命中只说明有相应文字，旧人员、价格、年限和承诺须按本次依据逐项处理。

| 命中位置 | 如何回看 |
|---|---|
| `filename` | 文件名命中，不能推定正文也命中 |
| `table`、`block` | 正文顶层表号和正文块号，从 1 起，可对应 `word --table` 或 `--blocks`。嵌套表归入外层表 |
| `paragraph`、`following_table` | 顶层段落序号。若紧接着有表，附下一张表的号，先核实标题与表格关系 |
| `page` | PDF 原件物理页，从 1 起。实际回看页面和签章 |
| `line` | UTF-8 的 TXT、MD、CSV、TSV 文件行号，从 1 起 |

采用后在对应分项留下原件位置和页表号。用 `checkpoint --watch` 引用所依赖的证据，`--file` 指向分项成果。以后 `resume` 可提示文件缺失或哈希变化。不要把整份候选清单当作已采用材料。

## 识别检索盲区

- `unmatched` 列出未命中的关键词，`gaps` 列出失效路径、跳过的链接、超限、损坏、加密、无文字页和不支持的格式等。先查这些位置，再决定是否缺件。只有本次范围内命中所有词且无已发现的缺口和同名冲突才返回 `ok`。有缺口、冲突或未命中返回 `partial`，有错误且没有任何可查文件返回 `failed`。
- 递归时跳过隐藏项和常见临时文件，不跟随用户符号链接。单件上限 128 MiB，DOCX 正文 XML、收件清单和单行文本各限 16 MiB。每份文件最多列 100 处正文命中，超限会提示。DOCX 仅查正文顶层段落和表格内文字，未查页眉页脚及图片。PDF 仅查文字层，带页码或水印的扫描页也可能漏掉图片里的字。拆词、跨行、修订和提取顺序都可能影响结果。工具不做 OCR、不上传。
- 默认只输出结果。确需交接时用 `--out "$NEW_PRIVATE_JSON"` 在代码仓库和 Skill 外新建私有 JSON。保留路径、检索词、哈希及位置，不保存正文片段。该文件只是当次快照，含敏感信息，留在内部目录，禁止提交到代码仓库或放入外发稿。
