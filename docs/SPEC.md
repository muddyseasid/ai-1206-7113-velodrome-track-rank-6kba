# velodrome_track_rank 规格契约文档

## 1. 数据结构与字段契约

### 1.1 骑手预约上下文 (`RiderContextProfile`)

| 字段 | 类型 | 合法范围 / 枚举 | 说明 |
|---|---|---|---|
| `rider_id` | `str` | 非空字符串 | 骑手唯一标识 |
| `bike_type` | `str` | `track_fixed`, `sprint_carbon`, `pursuit_aero`, `keirin_steel` | 拒收带刹车公路车/山地车/电动辅助车 |
| `max_bank_deg` | `float` | `[15.0, 52.0]` | 骑手可承受最大赛道倾角（度） |
| `target_pace_group` | `str` | `sprint`, `pursuit`, `endurance` | 目标配速组别（支持别名规范化） |
| `preferred_start_min` | `int` | `[0, 1440)` | 期望窗口起始分钟（含） |
| `preferred_end_min` | `int` | `(preferred_start_min, 1440]` | 期望窗口结束分钟（不含） |
| `fitness_tier` | `str` | `elite`, `competitive`, `club`, `novice` | 体能等级及速度权重系数 |
| `tire_width_mm` | `float` | `[18.0, 28.0]` | 管胎宽度（毫米） |
| `tire_pressure_psi` | `float` | `[95.0, 205.0]` | 管胎气压（PSI） |
| `top_k` | `int` | `[1, 50]` | 返回推荐时段上限 |

### 1.2 赛道遥测特征通道 (`TRACK_FEATURE_NAMES`)

- `track_humidity_pct`：木质馆内相对湿度（%）
- `bank_friction_mu`：松木斜坡与管胎静摩擦系数
- `lane_speed_kph`：道次基准巡航/冲刺速度（km/h）
- `plank_wear_idx`：木板表面磨损指数
- `air_density_kgm3`：馆内空气密度（kg/m³）

### 1.3 半开维护窗 (`MaintWindow`)

- 所有时段与维护窗严格采用分钟级半开区间 `[start_min, end_min)`，满足 `0 <= start_min < end_min <= 1440`。
- 相交判据：`slot_start < eff_maint_end and eff_maint_start < slot_end`，其中 `eff_maint_start = max(0, start_min - maint_buffer_minutes)`、`eff_maint_end = min(1440, end_min + maint_buffer_minutes)`。

## 2. 核心数学公式与数值容限

### 2.1 Welford 在线标准化

对每个通道递推维护样本计数 $n$、均值 $\mu_n$ 与二阶中心矩累加量 $M_{2,n}$：
$$
\delta = x_n - \mu_{n-1}, \quad \mu_n = \mu_{n-1} + \frac{\delta}{n}, \quad M_{2,n} = \max\left(0,\ M_{2,n-1} + \delta (x_n - \mu_n)\right)
$$
方差 $\sigma^2 = M_{2,n} / (n - \text{ddof})$，标准化输出：
$$
z(x) = \begin{cases} 0.0, & \sigma^2 \le 10^{-2}\varepsilon \land |x - \mu_n| \le \sqrt{\varepsilon} \\ \frac{x - \mu_n}{\sqrt{\sigma^2 + \varepsilon}}, & \text{其他} \end{cases}
$$

### 2.2 极值平移 LogSumExp、温度缩放 Softmax 与 Helmholtz 自由能

给定温度 $T > 0$ 与候选分值 $z_1, \dots, z_m$，令 $s_i = z_i / T$、$s_{\max} = \max_i s_i$：
$$
\text{LSE}(s) = s_{\max} + \ln\sum_{i=1}^m \exp(s_i - s_{\max}), \quad p_i = \frac{\exp(s_i - s_{\max})}{\sum_{j=1}^m \exp(s_j - s_{\max})}
$$
$$
E(z; T) = -T \cdot \text{LSE}(z / T)
$$
在 `±500` 量级 logits 下，相对 60 位高精度 `Decimal` 参考值最大绝对误差 `< 1e-6`。当 $E(z; T) > \text{max\_free\_energy}$ 或特征标准化偏离超出安全阈值时触发 OOD 拒识。

### 2.3 Hamilton 最大余额配额与场次临近衰减

- 配额分配：先取各组配额下界 $\lfloor w_g / \sum w \cdot K \rfloor$，按小数余数降序补齐差额至 $\sum_g q_g = K$。
- 场次临近衰减：$\text{final\_score}_i = \text{base\_score}_i \cdot \exp(-\lambda \cdot \max(0, \text{lead\_hours}_i))$。批处理仅按 `valid_mask` 对有效样本独立计算，单条与混长短批处理得分差 `< 1e-6`。

### 2.4 SHA-256 哈希链与原子导出

- 创世前置哈希为 64 个 `'0'`；第 $k$ 条记录摘要对规范化 JSON `{"config_hash", "entry_id", "payload", "prev_hash"}` 计算 SHA-256。
- 文件导出通过同目录临时文件、`flush()`、`os.fsync()` 与 `os.replace()` 完成。

### 2.5 修板先行终排、滑窗不可避免超限与回执对账

精排接口 `POST /api/track/rank` 的终排装配严格按以下顺序执行：

1. **半开维护窗先行过滤**：所有通过安全护栏的候选先按 §1.3 的有效半开窗（含 `maint_buffer_minutes` 外扩、按 `zone` 作用域）过滤；碰撞候选写入排除台账，原因形如 `MAINT_WINDOW_OVERLAP:<activity>` 并带 `window_id` 与原始/有效区间。被安全护栏拦截的候选进入 `safety_blocked_slots`。
2. **存活供给配额**：以过滤后各组实际供给为输入，对 `min(top_k, 存活总数)` 执行 Hamilton 最大余额分配，再按供给上限裁剪并把缺额按配额权重降序再分配给有余量的组；结构化 `supply_shortfalls` 记录 `{pace_group, target_quota, available_supply, short}`，`target_quotas` 之和恒等于最终返回数（不超过 `top_k`）。
3. **临近衰减得分**：`final_score = calibrated_prob · exp(-λ · max(0, lead_hours))`，组内按 `(-final_score, -raw_logit, slot_id)` 确定候选头。
4. **滑窗严格优先终排**：逐位从各组当前最优剩余候选中选择；严格可行判据与 mixer 一致——候选组不得出现在最近 `sliding_window_size - 1` 个已选组中，且同组连续尾长小于 `max_consecutive_same_group`。选择优先级为：配额内严格候选 → 配额已满但有富余供给/未列配额组的严格候选（跨组补位）→ 配额内放宽候选 → 富余/未列配额放宽候选 → 无候选则终止。
5. **补满与留空策略**：只要仍有存活候选就优先补满；若某一位不存在任何严格可行候选，则允许带原因补位并在 `overflow_reasons` 中记录 `reason_code="SLIDING_WINDOW_CAP_UNAVOIDABLE"`、位次、槽位、组、最近窗口组与 `strict_alternative_available=false`。只有存活候选耗尽导致 `returned_count < top_k` 时才产生 `deficits`，原因码为 `NO_SURVIVING_CANDIDATES_AFTER_MAINT_FILTER`（零存活）或 `SUPPLY_SHORTFALL_AFTER_MAINT_FILTER`（供给/配额不足），并带 `missing_count` 与 `first_unfilled_position`。因此终排中的每一处滑窗超限都必须是“无其他配速组可补位”的不可避免超限。
6. **回执与凭证对账**：响应 `final_recommendation` / `receipt` 与日志凭证 payload 共享同一规范化对账核心 `reconciliation`（`request_id, config_hash, rider_id, requested_k, returned_count, final_order, final_groups, target_quotas, realized_counts, deficits, overflow_reasons, excluded_slot_ids`），其 SHA-256 摘要 `reconciliation_digest = "sha256:" + sha256(canonical_json(core))` 同时写入响应与 `velodrome_journal_entries.payload_json`；`GET /api/track/receipt?request_id=` 重算摘要并校验哈希链，返回 `reconciled` 与 `mismatches`。响应中的 `diversity_mix.items` 与 `maint_rerank.kept_slots` 的顺序必须与 `final_recommendation.final_order` 逐槽一致。

## 3. 错误码与状态桶约定

- 请求参数或领域约束违例：HTTP `400`，返回 `{"ok": false, "error_code": "...", "message": "..."}`
- 策略版本乐观锁冲突：HTTP `409`，`error_code = "STALE_POLICY_VERSION"`
- 回执对账请求缺少 `request_id`：HTTP `400`，`error_code = "MISSING_REQUEST_ID"`；凭证不存在：HTTP `404`，`error_code = "RECEIPT_NOT_FOUND"`
- 终排审计原因码（业务结果，不改变 HTTP `200`）：缺额 `NO_SURVIVING_CANDIDATES_AFTER_MAINT_FILTER` / `SUPPLY_SHORTFALL_AFTER_MAINT_FILTER` / `FINAL_CAPACITY_BOUND`；超限 `SLIDING_WINDOW_CAP_UNAVOIDABLE`；维护排除 `MAINT_WINDOW_OVERLAP:<activity>` / `INVALID_SLOT_INTERVAL`
- 离线评测分桶状态：`VALID`、`EMPTY_RELEVANT_SET`、`ALL_NEGATIVE_BUCKET`、`EMPTY_PREDICTIONS`
