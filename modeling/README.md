# HCM-Traffic · Modeling (`modeling/`) — DS111 Phase 2B

Thư mục mã nguồn độc lập cho bài toán hồi quy dự báo chỉ số ùn tắc **`ci(t + 15 phút)`** trên bộ dữ liệu train **`20261213_main12_v1`** (12 hướng thuộc 8 đường, 14 ngày `19/11–03/12/2026`, vắng `23/11`).

- **Môi trường tách biệt:** Sử dụng `.venv-modeling` riêng và `modeling/requirements-ml.txt`, không cài vào môi trường collector ở thư mục gốc.
- **Không lưu dữ liệu trong Git:** Dữ liệu `analytical.csv` (SHA-256 `8359155b18f5d60d1171241a3fb851dda72c4236237aa83ea517e166c51e39bd`) được đọc từ thư mục giải nén ngoài Git thông qua tham số `--data-path`.
- **Biến tĩnh dẫn xuất (`signal_density_per_km`):** Không có sẵn trong `analytical.csv`, được tạo động trong `modeling/src/features.py` bằng `1000.0 * signal_count / segment_length_m` mà không sửa dataset nguồn.

## Cài đặt môi trường độc lập

```powershell
python -m venv .venv-modeling
.\.venv-modeling\Scripts\Activate.ps1
pip install -r modeling/requirements-ml.txt
```

## Chạy thực nghiệm Phase 2B (`B-2B-02` → `B-2B-05`)

```powershell
python -B modeling/run_phase2b.py --data-path D:\hcm_traffic_test\phase2a\analytical.csv
```

Lệnh trên tự động:
1. Xác minh SHA-256, kích thước `6.216 × 90`, tính duy nhất 2 khóa và 7 cờ chất lượng của `analytical.csv`.
2. Đếm mẫu 3 nhánh riêng độc lập (`t−5m` và `t−10m`) và kiểm tra 3 fold mở rộng (`1.179`, `1.175`, `794` → tổng `3.148` khóa đánh giá).
3. Chạy **B1 Persistence** (bản nguyên bản kèm độ phủ & bản có dự phòng lịch sử), **B2 Historical Mean**, **B3 Hybrid Persistence–History** ($\alpha \in [0, 1]$ fit trên train từng fold bằng lịch sử chỉ từ quá khứ) và **Ridge Regression** cho cả 2 độ trễ `t−5m` và `t−10m`.
4. In đầy đủ bảng đếm mẫu và bảng điểm (**MAE chính, RMSE phụ, N, độ phủ từng fold, MAE gộp, MAE cân bằng theo ngày**).

## Chạy bộ kiểm thử chống leakage & biên (`B-2B-06`)

```powershell
python -B -m unittest discover -s modeling/tests -v
```
