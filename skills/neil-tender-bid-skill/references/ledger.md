# 从原文行段生成首次拆标工作账

`start` 或 `init` 之后，先按[采购依据规则](workflow.md#phase-0完整来源和九列总账)核对控制文件和原页。操作者判断哪些原文合读、产生什么要求、哪些例外或问题未解决。`ledger` 据此回填 `sources.json` 的覆盖记录和 `requirements.csv` 的九列。两份文件仍是后续唯一依据。拆标输入是私有工作底稿，放在获准业务目录，不进代码库。

## 读取、预览和写入

```bash
python3 -B "<skill-root>/scripts/tender.py" ledger --project "<项目目录>"
python3 -B "<skill-root>/scripts/tender.py" ledger --project "<项目目录>" --source "采购.txt" --page 1 --page 2
python3 -B "<skill-root>/scripts/tender.py" ledger --project "<项目目录>" --input "<拆标判断.json>"
python3 -B "<skill-root>/scripts/tender.py" ledger --project "<项目目录>" --input "<拆标判断.json>" --apply --expected-digest "<预览的 digest>"
python3 -B "<skill-root>/scripts/tender.py" check --project "<项目目录>" --full
```

1. 前两行均只读。来源按登记文件名选择，`lines` 的键是从 1 起算的行号，空行占号。PDF 取物理页，DOCX 取逻辑单元 1 及部件、段落编号。已有 OCR 时显示包含有据修正的工作文字。若有 `source_issues`，先核对原件与登记版本。
2. 把本次 `base_digest` 和下列判断填入 JSON。筛选只影响显示范围，输入须列全每个必要采购来源的全部页。已有排除记录的参考资料不能当作当前要求。不能靠本命令删减来源。
3. 第三行只预览。核对每条引文、位置、适用条件、例外、后果、证明及反向覆盖，逐项看 `findings`。有错先改判断再预览。旧指纹不能用于变化后的输入、原件或工作账。
4. 第四行只在需要把候选写入空账时运行。`partial` 表示仍有待核项，可按当前依据保留工作稿，退出码为 1。看 `applied` 判断是否已写入。`failed` 表示失败，先看错误或原件异常。第五行重读实际两账。已用团队表时再预览 [bind](workbook.md)，核对章节和未分派要求。
5. 已有非空总账、覆盖、原页阅读记录或冻结文件时只读，接续原账。写入使用本机项目锁，跨设备仍指定一端编辑。突发断电或云盘冲突后先比对两账和原件。`ledger` 不登记冻结。确需冻结时按[人工冻结规则](workflow.md#4-g1g2-与人工冻结)单独办理，使用 `check` 给出的指纹。

## 合成示例

假设 `采购.txt` 两页用换页符分隔。第 1 页三行依次为“第一章”、空行、“证明须在有效期内，”。第 2 页首行为“但延期证明除外。”。仅据已读文字列出候选，暂未完成版本和原页复核。

```json
{
  "base_digest": "<本次只读返回的 base_digest>",
  "pages": [
    {"source": "采购.txt", "page": 1, "blocks": [
      {"lines": [1, 2], "status": "no_requirement", "note": "章名和空行，无独立义务"},
      {"lines": [3, 3], "ids": ["R1"], "role": "主", "location": "第一章首段", "anchor": "有效期内"}
    ]},
    {"source": "采购.txt", "page": 2, "blocks": [
      {"lines": [1, 1], "ids": ["R1"], "role": "主", "location": "首段续行", "anchor": "延期证明"}
    ]}
  ],
  "requirements": [
    {"id": "R1", "requirement": "普通证明须在有效期内", "consequence": "证明效力，未写明不满足的程序后果",
     "condition": "延期证明除外", "proof": "证明文件", "clarification": "延期证明的认定标准待核", "status": "待复核"}
  ]
}
```

- `lines` 是含首尾的两个行号，`[1, 2]` 包括第 1、2 行，单行用 `[3, 3]`。按原文顺序逐块划分，行段连续，不重叠、不漏行。`anchor` 取本段内有辨识度的原文短语，程序逐字匹配并摘取整段。段外的条件、脚注和后果须另选相应行段，不能靠短语推断。
- `ids` 可列多项。同一要求跨段或跨来源时重复引用同一编号，判断只写一次。`role` 按实际关系填“主”“补”“修”或“冲突”。`location` 写原章节、表格行列或注释，必要时注明印刷页。程序补上文件名、页码及行号。相同关系的连续页尾和页首合并成一个页段，其他独立引文以单独一行 `---` 分隔。
- 有编号的段落记为 `requirements_found`。没有编号的段落写明 `note`，待核用 `needs_review`，无法读取用 `unreadable`，确已判断没有独立要求才用 `no_requirement`。无文字页也须列出并填 `"blocks":[]`，未经核实保持原读取状态。
- 每项判断须填写示例的七个字段。状态为“待复核”“待澄清”“已确认”或“已被补遗取代”。冲突或待澄清须写明 `clarification` 的具体分歧或处理依据，无疑点时可用空字符串。确已整体替代的旧项，在该栏写“替代要求：R2”，指向同账中已确认的现行项。未核清时保留待复核。局部补遗保留原编号，另引“修”段落。

## 已实际完成的核对如何登记

以下各项独立选填。未完成就保留待核，不能为通过检查补写。输入不接受自填引文、来源位置整列、读取指纹或批准记录。

| 填写位置 | 仅据实际核对记录 |
|---|---|
| 顶层 `versions` | 以登记文件名为键、实际采用版本为值 |
| 顶层 `scope` | 填 `status`、`basis` 和 `missing` 数组。列明控制范围依据及实缺来源，有缺件用 `needs_review`，已核齐才用 `confirmed` |
| 每页 | 原页结构、内容已核对时填 `"read_status":"verified"` 和具体 `read_basis`。OCR 仅在此时绑定版本指纹。实核空白页另填 `"blank_verified":true` |
| 每个行段 | `checks` 数组仅列该段实际已核的结构 `structure`、语义 `meaning`、风险 `risk`。未填不会自动补全 |
| 顶层 `cross_checks` | 按跨页和附件引用 `references`、计分 `scoring`、表式 `forms` 分项，各填 `status`（通过、不适用、待核）及实际 `basis` |
