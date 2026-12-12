# 请求字段和参照关系

- `campaign` 读取 client, quota，关联 无外部记录。示例请求 `{"ref": "braille-1", "client": "纸墨所", "quota": 160}`。
- `variant` 读取 campaign_key, label, active，关联 campaigns。示例请求 `{"ref": "v-a", "campaign_key": "braille-1", "label": "凸点提示", "active": true, "campaigns": "braille-1"}`。
- `allocation` 读取 variant_key, percent, exclusive，关联 variants。示例请求 `{"ref": "bucket-a", "variant_key": "v-a", "percent": 50, "exclusive": true, "variants": "v-a"}`。
- `exposure` 读取 allocation_key, actor, converted，关联 allocations。示例请求 `{"ref": "show-1", "allocation_key": "bucket-a", "actor": "a-17", "converted": true, "allocations": "bucket-a"}`。
- `fuse` 读取 exposure_key, failures, threshold，关联 exposures。示例请求 `{"ref": "fuse-1", "exposure_key": "show-1", "failures": 1, "threshold": 5, "exposures": "show-1"}`。
- `replate` 读取 campaign, from_variant, to_variant, stations, move, reason, day, lane，关联 campaigns 与 variants。`stations` 每项写 `workstation`、`packed`、`school`。示例请求 `{"ref": "replate-1", "campaign": "braille-1", "from_variant": "v-a", "to_variant": "v-b", "stations": [{"workstation": "station-02", "packed": true, "school": "school-north"}], "move": ["station-02"], "day": "2026-12-09", "lane": "west-press"}`。
- `replate-receipt` 读取 replate, workstation, day, lane，关联 replates。示例请求 `{"replate": "replate-1", "workstation": "station-02", "day": "2026-12-09", "lane": "west-press"}`。
