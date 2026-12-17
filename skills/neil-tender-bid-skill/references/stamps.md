# 签章办理及回填

用于已经排好版、尚未电子签名的 PDF。先确认所用母稿和各方签章责任。工具不核定授权，不签名、不盖章、不提交，也不把勾选项认定为签章真实。电子签原件整份保留。要更改已电子签的内容，应从获准的可编辑稿重新办理签署。

所有示例均为合成格式。文名、签署人、是否须盖章或取得其他人确认，以本次采购文件及实际授权为准。内部办理 CSV 和页映射不要随标上传。

## 1. 只读取得母稿版本

```bash
python3 scripts/tender.py stamps --master "$MASTER_PDF"
```

返回 `sha256`、`page_count`、`eligible`。发现签名标记、权限项、表单域或交互组件时，保留原件并停止加工。此项为保守的结构筛查，不能替代电子签名验证。已知电子签文件即使筛查未识别也不得拆改。未取得明确用印页码时只做本步。

## 2. 从同一母稿生成办理包

按实际 PDF 逐页核对，用下列字段准备计划。把示例中的页数和哈希全部换成上一步的实际值。

```json
{
  "master_sha256": "与本次原始PDF字节完全相符的SHA-256",
  "page_count": 6,
  "pages": [
    {
      "page": 4,
      "printed_page": "3",
      "title": "授权文件",
      "party": "签署机构",
      "signature": "负责人签字",
      "seal": "加盖机构公章",
      "confirmation": "核对授权范围及期限"
    }
  ],
  "index": [
    {"page": 4, "printed_page": "3", "title": "授权文件", "anchor": "授权委托书"}
  ]
}
```

- `page` 从 PDF 第 1 个物理页面起算，含封面。印刷页码按页面原样登记，无编号的页面直接写“无印刷页码”。不要预设封面导致一页偏移。
- 每张用印页只出现一次，同页多方分别写明各方责任。无需某项时按真实要求填写“无需”，未确定时写明待核事项。抽页顺序沿用 `pages` 数组顺序。
- `index` 可省略，提供时另生装配索引。可以填写无需用印的章节首页。可选的 `anchor` 按去空白后的 PDF 文本检查指定页，定位不到则停止本次抽页。扫描件没有可靠文本时省略该字段，核对实际页面。文字命中不能证明印刷页码、页眉、标题位置和正文无误。

```bash
python3 scripts/tender.py stamps --master "$MASTER_PDF" --plan "$PLAN_JSON" --out-dir "$NEW_PACKET"
python3 scripts/tender.py stamps --verify "$NEW_PACKET/page_map.json" --master "$CURRENT_PDF"
```

在新目录内生成待用印部分、常规部分（全部抽取时无此文件）、内部签章办理清单、可选的装配索引和 `page_map.json`。母稿原字节不变。输出的 `packet_sha256` 对应办理包的页映射文件，`stamp_sha256` 对应用印部分。CSV 只用于阅读，实际签署和复核记录写在回签映射中。工具对已发起的 CSV 文件做哈希校验，另存工作副本再做批注。

核验会检查原母稿、页面映射和所有派生文件。另存了新候选时，加 `--master` 明确指定拟采用的文件。任何版本变化都先核对差异，重新生成办理包。没有指定新候选时只能核对原路径，不会猜测其他文件是否已经取代原稿。

## 3. 按逐页证据回填纸质扫描件

先逐项核对办件内容、签章位置、日期、权限、印刷页和方向。下面的空值只是输入骨架。各核对项只有完成实际复核且结果符合要求后方可填 `true`。明确无需某项时仍须核实免除依据，在 `basis` 写明。没有人工结论不得代填。

```json
{
  "master_sha256": "",
  "stamp_sha256": "",
  "packet_sha256": "",
  "pages": [
    {
      "page": 4,
      "path": "签章扫描件.pdf",
      "sha256": "",
      "page_count": 1,
      "source_page": 1,
      "paper_scan": false,
      "content_checked": false,
      "signature_checked": false,
      "seal_checked": false,
      "confirmation_checked": false,
      "confirmed_by": "",
      "basis": ""
    }
  ]
}
```

`path` 以回签映射 JSON 所在目录为基准，可写绝对路径。扫描件的 `sha256` 与 `page_count` 也可先用 `stamps --master` 只读取得。每一行的 `source_page` 是该扫描件的物理页，`page` 是拟替换的母稿物理页。回签顺序可以与抽页不同，不能重复使用同一张扫描页。需覆盖全部用印页，不能增加、漏掉或重复回填目标。

```bash
python3 scripts/tender.py stamps --verify "$NEW_PACKET/page_map.json" --master "$CURRENT_PDF" \
  --returns "$RETURNS_JSON" --out-dir "$NEW_REVIEW"
python3 scripts/tender.py stamps --verify "$NEW_REVIEW/page_map.json" --master "$CURRENT_PDF"
```

只接受已人工核实的纸质回签整页扫描。要求能定位该页直接绘制的图像，不处理电子签、批注层、空白页、纯文本页，或无法可靠识别的嵌套图像。不会摘取或迁移单独的签名、印章。结构检查无法判断图像是否为真实签章页。

回填另存为待复核 PDF 和新的 `page_map.json`。页映射保留来源、物理页、文件摘要及逐页核实依据。原母稿、原始回件和办理包均不覆盖。裁切尺寸（点）或旋转角度不同的页在 `geometry_review` 中列示，返回 `partial`，工具不擅自旋转、裁边或缩放。

## 4. 工作稿的复核

在原生阅读器核对整册，重点检查回签页和前后页、清晰度、页面尺寸、签章位置、页眉、目录、跳转、书签、隐私及附件。工具只核对绑定版本、明示的页面和有限结构。复杂 PDF 可能含有旧批注、隐藏内容或无法保留的交互功能，不能将回填当作脱敏处理。要更改源稿或扫描件时保留历史，选新目录重新处理。

只有在实际核对后，才由合稿人将采用文件的准确版本和证据同步到原有项目记录，并按对应阶段执行 [文件集核对](assembly.md)。签章包及回填命令不会修改采购要求、负责人决定、签章批准或递交状态。
