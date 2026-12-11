# Báo cáo Day 25: SRE cho dịch vụ LLM

Họ tên: Võ Huy Hoàng · MSSV: 2A202603397 · Máy đo (CPU, số lõi, OS, Python): Windows, Python 3.12.10

Mọi số liệu dẫn kèm đường dẫn tệp trong `results/`.

## Phần A: SLI, SLO và baseline

**A1.** SLI đã chọn và lý do tách TTFT/TPOT: Chọn TTFT (Time To First Token, p95 ≤ 800 ms) và Availability (≥ 99% trong 30 ngày). Tách TTFT và TPOT vì với LLM streaming, TTFT phản ánh độ trễ cảm nhận ban đầu (xếp hàng + prefill), còn TPOT phản ánh tốc độ sinh token sau khi đã bắt đầu stream; gộp chung một con số latency sẽ che khuất nghẽn hàng đợi.

**A2.** p95 TTFT tự tính và so với `results/baseline.json`: Trong `results/baseline.json`, p95 TTFT = `187.0 ms` (≤ 800 ms), success = `1.0` (≥ 0.99), `meets SLO: True`.

**A3.** Error budget 30 ngày (phút, số request lỗi ở 300 req/phút): Với 99% availability trong 30 ngày, error budget = $30 \times 24 \times 60 \times 1\% = 432$ phút. Ở mức 300 req/phút, tổng request 30 ngày là $30 \times 24 \times 60 \times 300 = 12,960,000$ req, tương ứng tối đa $129,600$ request lỗi.

## Phần B: Resilience dưới chaos

**B1.** Bảng trước/sau theo từng hook:

| Thay đổi | errors: success / p95 / amp | outage: success / p95 / amp | ratelimit: success / p95 / amp |
|---|---|---|---|
| starter (`results/before/chaos.json`) | 0.7681 / 172.0 ms / x1.0 | 0.0 / None / x1.0 | 0.8519 / 204.0 ms / x1.0 |
| Retry + Backoff + CircuitBreaker + Fallback (`results/chaos.json`) | 1.0 / 219.0 ms / x1.29 | 1.0 / 187.0 ms / x1.304 | 0.9012 / 1687.0 ms / x1.691 |

**B2.** Status được retry và lý do: Chỉ retry `429` (rate limit) và nhóm `5xx` (`500 <= status < 600`) vì đây là lỗi tạm thời phía provider/hạ tầng có khả năng thành công khi thử lại; không retry `400/401/403/404` vì lỗi client có thử lại cũng vẫn lỗi và gây lãng phí tài nguyên.

**B3.** Đánh đổi `retry-after` với TTFT ở `ratelimit`: Tôn trọng `retry-after` giúp tránh gửi request quá sớm khi bị 429, nhưng nếu `retry-after` quá dài sẽ làm tổng TTFT vượt ngưỡng 800 ms. Do đó cần giới hạn trần (`cap_s = 0.4 s`) trong `backoff_delay` để không tự làm vỡ SLO TTFT.

## Phần C: Công bằng giữa tenant và load shedding

**C1.** Cách chọn `tenant_rate_per_s`, `tenant_burst`: Chọn `tenant_rate_per_s = 6.0` và `tenant_burst = 10` để đủ phục vụ tenant bình thường (`shop` 5 req/s) nhưng cắt bớt lưu lượng của tenant spam (`noisy` 30 req/s xuống còn ~6 req/s), giữ tổng tải dưới ngưỡng ~15 req/s của provider.

**C2.** 503 sớm so với xếp hàng, số `shop`/`noisy` trước và sau: Trả 503 sớm (`should_shed` khi `inflight >= 12` hoặc `recent_p95_ttft_ms > 800.0`) giúp fail-fast thay vì dồn hàng đợi làm nổ TTFT của mọi tenant. Trong `results/fairness.json`: trước khi sửa `shop good = 0.1667, p95 = 9968.0 ms` (`noisy good = 0.0557`); sau khi sửa `shop good = 0.9722, p95 = 328.0 ms` (`noisy good = 0.2197`).

**C3.** Token bucket khi có nhiều replica và bản production: Khi scale nhiều replica gateway, token bucket in-memory trên từng instance sẽ bị nhân lên theo số replica. Bản production cần dùng bộ đếm tập trung (ví dụ Redis + Lua script / atomic rate limiter) hoặc chia đều quota theo số replica.

## Phần D: Capacity, đầu gối, Little's law

**D1.** Đầu gối trước và sau, goodput theo offered: Trong `results/ramp.csv` và `results/ramp_meta.json`, từ 4 → 12 req/s goodput tăng tuyến tính (`good = 1.0`); tại **16 req/s** goodput đạt đỉnh `16.83 req/s` (`p95 TTFT = 484.0 ms`, `good = 0.9619`) và bão hòa quanh `16.17–16.5 req/s` ở mức 20–28 req/s (trong khi `p95 TTFT` được giữ ổn định ~485–500 ms nhờ shedding/rate-limit).

**D2.** Kiểm Little's law: Theo định luật Little $L = \lambda W$, `main-large` có $L = 6$ slot decode; với thời gian xử lý trung bình $W \approx 0.37\text{ s}$, thông lượng tối đa $\lambda = L / W \approx 6 / 0.37 \approx 16.2\text{ req/s}$, khớp với điểm đầu gối ~16 req/s đo được ở `ramp`.

**D3.** Số replica cho 60 req/s và giả định: Với năng lực ~16 req/s mỗi instance (giả sử mỗi replica có quota/slot độc lập tương đương và giữ mức tải an toàn ~75–80% để có dự phòng), cần khoảng $\lceil 60 / (16 \times 0.8) \rceil = 5$ replica (tối thiểu 4 replica nếu chạy sát ngưỡng).

## Phần E: Cảnh báo, runbook, postmortem

**E1.** Ngưỡng và % budget mỗi rule: Trong `submission/alerts.json` (và kết quả `results/alerts.json`):
- `fast-burn-1h-5m` (`page`): `long=60m, short=5m, burn_rate=14.4` → đốt **2%** error budget 30 ngày trong 1 giờ.
- `slow-burn-6h-30m` (`page`): `long=360m, short=30m, burn_rate=6.0` → đốt **5%** error budget 30 ngày trong 6 giờ.
- `chronic-burn-3d-6h` (`ticket`): `long=4320m, short=360m, burn_rate=1.0` → đốt **10%** error budget 30 ngày trong 3 ngày.

**E2.** Runbook cảnh báo page nhanh:
1. Kiểm tra dashboard gateway: xác định tỉ lệ lỗi (`503`/`429`) và `p95 TTFT` theo từng model (`main-large` vs `fallback-small`) và từng tenant.
2. Nếu `main-large` lỗi liên tục: xác nhận `CircuitBreaker` đã chuyển sang `open` và traffic đã fallback sang `fallback-small`.
3. Nếu một tenant spam gây nghẽn: kiểm tra `TokenBucket` / `should_shed`, giảm `tenant_rate_per_s` hoặc cô lập tenant đó.
4. Nếu lỗi do provider rate-limit (`429`): kiểm tra quota ITPM, giảm `max_attempts` hoặc tăng `cap_s` tạm thời, liên hệ provider nâng quota.

**E3.** Postmortem sự cố `fast_burn` (≤ 1 trang):
- **Tóm tắt**: Hệ thống kích hoạt cảnh báo `fast-burn-1h-5m` do tỉ lệ lỗi vượt 14.4× mức nền trong cửa sổ 5m/1h.
- **Nguyên nhân gốc rễ**: Provider gặp sự cố (503 / outage hoặc 429) kết hợp với retry không có circuit breaker / giới hạn tải ở phiên bản cũ làm khuếch đại tải và tăng TTFT vượt 800 ms.
- **Khắc phục**: Bật `CircuitBreaker`, `fallback-small`, `backoff_delay` có full jitter + cap, và `TokenBucket` + `should_shed`.
- **Hành động phòng ngừa (Blameless)**: Duy trì cảnh báo multi-window multi-burn-rate (`noise_pages: 0`), kiểm tra tải định kỳ bằng `ramp` và diễn tập chaos.

## Ghi chú dùng AI

Sử dụng AI hỗ trợ giải thích khái niệm SRE, hướng dẫn từng bước chạy `lab.py`, hướng dẫn cách viết `submission/policy.py`, cấu hình `submission/alerts.json` và verify lại các số liệu trong `REPORT.md`.
