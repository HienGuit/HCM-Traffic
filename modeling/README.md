# HCM-Traffic · Modeling (`modeling/`) — DS111 Phase 2B & Phase 3B.1

Thư mục mã nguồn độc lập cho bài toán hồi quy dự báo chỉ số ùn tắc **`ci(t + 15 phút)`** trên bộ dữ liệu train **`20261213_main12_v1_phase2a`** (12 hướng thuộc 8 đường, 14 ngày `19/11–03/12/2026`, vắng `23/11`, `6.216 × 90`, SHA-256 `8359155b18f5d60d1171241a3fb851dda72c4236237aa83ea517e166c51e39bd`).

- **Môi trường kiểm chứng:** Python `3.13.5` (tương thích Python `>=3.11`), phụ thuộc đã khóa trong `modeling/requirements-ml.txt` (`numpy==2.1.3`, `pandas==2.2.3`, `scikit-learn==1.6.1`).
- **Không lưu dữ liệu trong Git:** Khai báo đường dẫn tới `analytical.csv` qua biến môi trường `HCM_TRAFFIC_TRAIN_CSV` hoặc cờ `--data-path`.
- **Biến tĩnh dẫn xuất (`signal_density_per_km`):** Không có sẵn trong `analytical.csv`, được tạo động trong `modeling/src/features.py` bằng `1000.0 * signal_count / segment_length_m` mà không sửa dataset nguồn.

## Cài đặt trên máy sạch

```powershell
python -m venv .venv-modeling
.\.venv-modeling\Scripts\Activate.ps1
pip install -r modeling/requirements-ml.txt
```

## Chạy toàn bộ kiểm thử (0 skip khi cấp đúng train)

```powershell
$env:HCM_TRAFFIC_TRAIN_CSV = "D:\hcm_traffic_test\phase2a\analytical.csv"
python -B -m unittest discover -s modeling/tests -v
```

## Tái lập baseline Phase 2B

```powershell
python -B modeling/run_phase2b.py --data-path $env:HCM_TRAFFIC_TRAIN_CSV
```

## Chạy thực nghiệm Phase 3B.1 & xuất gói `ML_CSV_v1` (ra thư mục ngoài Git)

```powershell
python -B modeling/run_phase3b1.py `
  --data-path $env:HCM_TRAFFIC_TRAIN_CSV `
  --output-dir D:\hcm_traffic_test\phase3b_outputs
```

Lệnh trên thực hiện đầy đủ:
1. Chạy lưới khai báo trước trên `t_minus_5` cho **Ridge** (6 cấu hình), **Random Forest** (6 cấu hình, `seed=42`) và **HistGradientBoosting** (6 cấu hình, `seed=42`, `early_stopping=False`).
2. Chọn 1 cấu hình tốt nhất mỗi họ trên `t_minus_5` theo thứ tự: `MAE_oof` gộp → `RMSE_oof` gộp → thứ tự độ đơn giản (số chưa làm tròn), giữ nguyên cấu hình khi chấm độ nhạy `t_minus_10`.
3. Xuất và tự kiểm định (`sai số < 1e-12`) các tệp trong `--output-dir`: `chi_so.csv`, `du_doan.csv`, `manifest.json` (`ML_CSV_v1`), `du_doan_b1_raw.csv` (riêng cho Kiên) và `SO_SANH.csv`.
