//! Optional native Rust acceleration for Glance's hot liveness and geometry paths.
//!
//! Built with PyO3 (abi3-py311) for zero-copy access to NumPy buffers via Python's
//! C buffer protocol (`PyBuffer`). All call sites in Python keep exact pure-Python
//! fallbacks when this extension is not built or `GLANCE_DISABLE_NATIVE=1` is set.

use pyo3::buffer::PyBuffer;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyAny, PyBytes, PyDict, PyList, PyTuple};

const SQRT_2: f64 = std::f64::consts::SQRT_2;

// ---------------------------------------------------------------------------
// Low-level buffer extraction helpers (supports contiguous & strided NumPy)
// ---------------------------------------------------------------------------

/// Read an (N, 2) float64 buffer into a Vec<[f64; 2]>.
fn extract_points_2d(obj: &Bound<'_, PyAny>) -> PyResult<Vec<[f64; 2]>> {
    if let Ok(buf) = PyBuffer::<f64>::get(obj) {
        let shape = buf.shape();
        let item_count = buf.item_count();
        if item_count == 0 {
            return Ok(Vec::new());
        }
        if item_count % 2 != 0 {
            return Err(PyValueError::new_err("cannot reshape array into shape (N, 2)"));
        }
        let n = item_count / 2;
        if buf.is_c_contiguous() {
            let ptr = buf.buf_ptr() as *const f64;
            let mut out = Vec::with_capacity(n);
            unsafe {
                let slice = std::slice::from_raw_parts(ptr, item_count);
                for chunk in slice.chunks_exact(2) {
                    out.push([chunk[0], chunk[1]]);
                }
            }
            return Ok(out);
        }
        if shape.len() == 2 && shape[1] == 2 {
            let rows = shape[0];
            let s0 = buf.strides()[0];
            let s1 = buf.strides()[1];
            let base = buf.buf_ptr() as *const u8;
            let mut out = Vec::with_capacity(rows);
            unsafe {
                for r in 0..rows {
                    let row_ptr = base.offset(r as isize * s0);
                    let x = *(row_ptr as *const f64);
                    let y = *(row_ptr.offset(s1) as *const f64);
                    out.push([x, y]);
                }
            }
            return Ok(out);
        }
    }
    // Fallback for Python lists/tuples or non-float64 arrays: go through numpy.asarray(..., float64)
    let py = obj.py();
    let np = py.import("numpy")?;
    let arr = np.call_method1("ascontiguousarray", (obj, np.getattr("float64")?))?;
    let buf = PyBuffer::<f64>::get(&arr)?;
    let item_count = buf.item_count();
    if item_count == 0 {
        return Ok(Vec::new());
    }
    if item_count % 2 != 0 {
        return Err(PyValueError::new_err("cannot reshape array into shape (N, 2)"));
    }
    let ptr = buf.buf_ptr() as *const f64;
    let mut out = Vec::with_capacity(item_count / 2);
    unsafe {
        let slice = std::slice::from_raw_parts(ptr, item_count);
        for chunk in slice.chunks_exact(2) {
            out.push([chunk[0], chunk[1]]);
        }
    }
    Ok(out)
}

fn extract_f64_1d(obj: &Bound<'_, PyAny>) -> PyResult<Vec<f64>> {
    if let Ok(buf) = PyBuffer::<f64>::get(obj) {
        let n = buf.item_count();
        if n == 0 {
            return Ok(Vec::new());
        }
        if buf.is_c_contiguous() {
            let ptr = buf.buf_ptr() as *const f64;
            let slice = unsafe { std::slice::from_raw_parts(ptr, n) };
            return Ok(slice.to_vec());
        }
    }
    let py = obj.py();
    let np = py.import("numpy")?;
    let arr = np.call_method1("ascontiguousarray", (obj, np.getattr("float64")?))?;
    let buf = PyBuffer::<f64>::get(&arr)?;
    let n = buf.item_count();
    if n == 0 {
        return Ok(Vec::new());
    }
    let ptr = buf.buf_ptr() as *const f64;
    let slice = unsafe { std::slice::from_raw_parts(ptr, n) };
    Ok(slice.to_vec())
}

/// Fast borrow of a C-contiguous `(N, 2)` float64 NumPy array for batch planar evaluation.
/// Copies into a small stack/heap Vec if non-contiguous or non-f64.
fn extract_points_2d_fast(obj: &Bound<'_, PyAny>) -> PyResult<Vec<[f64; 2]>> {
    extract_points_2d(obj)
}

// ---------------------------------------------------------------------------
// Core geometry & homography kernels (pure f64, zero-allocation inner loops)
// ---------------------------------------------------------------------------

#[inline]
fn clamp_f64(value: f64, lower: f64, upper: f64) -> f64 {
    if value < lower {
        lower
    } else if value > upper {
        upper
    } else {
        value
    }
}

#[inline]
fn median_slice(vals: &mut [f64]) -> f64 {
    let n = vals.len();
    if n == 0 {
        return 0.0;
    }
    // NaN check mirrors numpy.median: if any NaN, return NaN.
    if vals.iter().any(|v| v.is_nan()) {
        return f64::NAN;
    }
    let mid = n / 2;
    let (_, mid_val, _) = vals.select_nth_unstable_by(mid, |a, b| a.total_cmp(b));
    if n % 2 == 1 {
        *mid_val
    } else {
        let upper = *mid_val;
        let lower = vals[..mid]
            .iter()
            .copied()
            .fold(f64::NEG_INFINITY, f64::max);
        0.5 * (lower + upper)
    }
}

#[inline]
fn normalizing_transform(pts: &[[f64; 2]]) -> Option<(f64, f64, f64)> {
    let n = pts.len();
    if n == 0 {
        return None;
    }
    let mut sx = 0.0_f64;
    let mut sy = 0.0_f64;
    for p in pts {
        sx += p[0];
        sy += p[1];
    }
    let inv_n = 1.0 / (n as f64);
    let cx = sx * inv_n;
    let cy = sy * inv_n;

    let mut sdist = 0.0_f64;
    for p in pts {
        sdist += (p[0] - cx).hypot(p[1] - cy);
    }
    let mean_dist = sdist * inv_n;
    if !mean_dist.is_finite() || mean_dist <= 1e-8 {
        return None;
    }
    Some((SQRT_2 / mean_dist, cx, cy))
}

#[inline]
fn solve_8x8(mut a: [[f64; 8]; 8], mut b: [f64; 8]) -> Option<[f64; 8]> {
    for col in 0..8 {
        let mut pivot_row = col;
        let mut pivot_abs = a[col][col].abs();
        for row in (col + 1)..8 {
            let v = a[row][col].abs();
            if v > pivot_abs {
                pivot_abs = v;
                pivot_row = row;
            }
        }
        if !pivot_abs.is_finite() || pivot_abs <= 1e-15 {
            return None;
        }
        if pivot_row != col {
            a.swap(col, pivot_row);
            b.swap(col, pivot_row);
        }
        let inv_diag = 1.0 / a[col][col];
        for row in (col + 1)..8 {
            let factor = a[row][col] * inv_diag;
            if factor != 0.0 {
                for c in (col + 1)..8 {
                    a[row][c] -= factor * a[col][c];
                }
                b[row] -= factor * b[col];
            }
        }
    }
    let mut x = [0.0_f64; 8];
    for row in (0..8).rev() {
        let mut sum = b[row];
        for c in (row + 1)..8 {
            sum -= a[row][c] * x[c];
        }
        let val = sum / a[row][row];
        if !val.is_finite() {
            return None;
        }
        x[row] = val;
    }
    Some(x)
}

#[inline]
fn denormalize(h: [f64; 8], src_t: (f64, f64, f64), dst_t: (f64, f64, f64)) -> [[f64; 3]; 3] {
    let (s1, cx1, cy1) = src_t;
    let (s2, cx2, cy2) = dst_t;
    let inv_s2 = 1.0 / s2;

    // hn = [[h0, h1, h2], [h3, h4, h5], [h6, h7, 1]]
    // t_src = [[s1, 0, -s1*cx1], [0, s1, -s1*cy1], [0, 0, 1]]
    // first = hn * t_src
    let tx1 = -s1 * cx1;
    let ty1 = -s1 * cy1;
    let f00 = h[0] * s1;
    let f01 = h[1] * s1;
    let f02 = h[0] * tx1 + h[1] * ty1 + h[2];
    let f10 = h[3] * s1;
    let f11 = h[4] * s1;
    let f12 = h[3] * tx1 + h[4] * ty1 + h[5];
    let f20 = h[6] * s1;
    let f21 = h[7] * s1;
    let f22 = h[6] * tx1 + h[7] * ty1 + 1.0;

    // t_dst_inv = [[inv_s2, 0, cx2], [0, inv_s2, cy2], [0, 0, 1]]
    // out = t_dst_inv * first
    [
        [
            inv_s2 * f00 + cx2 * f20,
            inv_s2 * f01 + cx2 * f21,
            inv_s2 * f02 + cx2 * f22,
        ],
        [
            inv_s2 * f10 + cy2 * f20,
            inv_s2 * f11 + cy2 * f21,
            inv_s2 * f12 + cy2 * f22,
        ],
        [f20, f21, f22],
    ]
}

fn solve_homography_core(
    src: &[[f64; 2]],
    dst: &[[f64; 2]],
    weights: Option<&[f64]>,
) -> Option<[[f64; 3]; 3]> {
    let n = src.len();
    if n != dst.len() || n < 4 {
        return None;
    }
    if let Some(ws) = weights {
        if ws.len() != n {
            return None;
        }
    }

    let src_t = normalizing_transform(src)?;
    let dst_t = normalizing_transform(dst)?;
    let (s1, cx1, cy1) = src_t;
    let (s2, cx2, cy2) = dst_t;

    let mut ata = [[0.0_f64; 8]; 8];
    let mut atb = [0.0_f64; 8];
    let mut kept = 0usize;

    for i in 0..n {
        let w2 = match weights {
            Some(ws) => {
                let raw = ws[i];
                if !raw.is_finite() || raw <= 0.0 {
                    continue;
                }
                raw
            }
            None => 1.0,
        };
        kept += 1;

        let x = s1 * (src[i][0] - cx1);
        let y = s1 * (src[i][1] - cy1);
        let u = s2 * (dst[i][0] - cx2);
        let v = s2 * (dst[i][1] - cy2);

        // Row 0: [x, y, 1, 0, 0, 0, -u*x, -u*y], rhs = u, weight = w2
        let ux = -u * x;
        let uy = -u * y;
        let wx = w2 * x;
        let wy = w2 * y;
        let wux = w2 * ux;
        let wuy = w2 * uy;

        // Upper-left 3x3 (shared structure with row 1's middle 3x3)
        let xx = wx * x;
        let xy = wx * y;
        let yy = wy * y;

        ata[0][0] += xx;
        ata[0][1] += xy;
        ata[0][2] += wx;
        ata[0][6] += wx * ux;
        ata[0][7] += wx * uy;

        ata[1][1] += yy;
        ata[1][2] += wy;
        ata[1][6] += wy * ux;
        ata[1][7] += wy * uy;

        ata[2][2] += w2;
        ata[2][6] += wux;
        ata[2][7] += wuy;

        ata[6][6] += wux * ux;
        ata[6][7] += wux * uy;
        ata[7][7] += wuy * uy;

        atb[0] += wx * u;
        atb[1] += wy * u;
        atb[2] += w2 * u;
        atb[6] += wux * u;
        atb[7] += wuy * u;

        // Row 1: [0, 0, 0, x, y, 1, -v*x, -v*y], rhs = v, weight = w2
        let vx = -v * x;
        let vy = -v * y;
        let wvx = w2 * vx;
        let wvy = w2 * vy;

        ata[3][3] += xx;
        ata[3][4] += xy;
        ata[3][5] += wx;
        ata[3][6] += wx * vx;
        ata[3][7] += wx * vy;

        ata[4][4] += yy;
        ata[4][5] += wy;
        ata[4][6] += wy * vx;
        ata[4][7] += wy * vy;

        ata[5][5] += w2;
        ata[5][6] += wvx;
        ata[5][7] += wvy;

        ata[6][6] += wvx * vx;
        ata[6][7] += wvx * vy;
        ata[7][7] += wvy * vy;

        atb[3] += wx * v;
        atb[4] += wy * v;
        atb[5] += w2 * v;
        atb[6] += wvx * v;
        atb[7] += wvy * v;
    }

    if kept < 4 {
        return None;
    }

    // Mirror symmetric upper triangle into lower triangle
    for r in 0..8 {
        for c in (r + 1)..8 {
            ata[c][r] = ata[r][c];
        }
    }

    let h = solve_8x8(ata, atb)?;
    Some(denormalize(h, src_t, dst_t))
}

#[inline]
fn apply_point(m: &[[f64; 3]; 3], p: [f64; 2]) -> [f64; 2] {
    let w = m[2][0] * p[0] + m[2][1] * p[1] + m[2][2];
    if w.abs() <= 1e-12 {
        p
    } else {
        let inv_w = 1.0 / w;
        [
            (m[0][0] * p[0] + m[0][1] * p[1] + m[0][2]) * inv_w,
            (m[1][0] * p[0] + m[1][1] * p[1] + m[1][2]) * inv_w,
        ]
    }
}

fn solve_robust_homography_core(
    src: &[[f64; 2]],
    dst: &[[f64; 2]],
    residuals_buf: &mut Vec<f64>,
    weights_buf: &mut Vec<f64>,
) -> Option<[[f64; 3]; 3]> {
    let n = src.len();
    if n != dst.len() || n < 4 {
        return None;
    }
    let mut current = solve_homography_core(src, dst, None)?;

    residuals_buf.resize(n, 0.0);
    weights_buf.resize(n, 0.0);

    for _ in 0..2 {
        for i in 0..n {
            let mapped = apply_point(&current, src[i]);
            residuals_buf[i] = (dst[i][0] - mapped[0]).hypot(dst[i][1] - mapped[1]);
        }
        // Compute median on a copy because median_slice reorders in place.
        let mut scratch = residuals_buf.clone();
        let med = median_slice(&mut scratch);
        let scale = if med > 1e-4 { med } else { 1e-4 };
        let cutoff = 4.685 * 1.4826 * scale;
        let inv_cutoff = 1.0 / cutoff;

        let mut survivors = 0usize;
        for i in 0..n {
            let u = residuals_buf[i] * inv_cutoff;
            if u >= 1.0 {
                weights_buf[i] = 0.0;
            } else {
                let t = 1.0 - u * u;
                let w = t * t;
                weights_buf[i] = w;
                if w > 0.0 {
                    survivors += 1;
                }
            }
        }
        if survivors < 6 {
            weights_buf.fill(1.0);
        }
        if let Some(refined) = solve_homography_core(src, dst, Some(weights_buf)) {
            current = refined;
        }
    }
    Some(current)
}

fn mat3x3_to_numpy<'py>(py: Python<'py>, m: [[f64; 3]; 3]) -> PyResult<Bound<'py, PyAny>> {
    let flat: [f64; 9] = [
        m[0][0], m[0][1], m[0][2], m[1][0], m[1][1], m[1][2], m[2][0], m[2][1], m[2][2],
    ];
    let bytes = unsafe { std::slice::from_raw_parts(flat.as_ptr() as *const u8, 9 * 8) };
    let py_bytes = PyBytes::new(py, bytes);
    let np = py.import("numpy")?;
    let arr = np.call_method1("frombuffer", (py_bytes, np.getattr("float64")?))?;
    arr.call_method1("reshape", ((3, 3),))?.call_method0("copy")
}

// ---------------------------------------------------------------------------
// Python-exposed geometry functions
// ---------------------------------------------------------------------------

#[pyfunction]
#[pyo3(signature = (source, destination, weights=None))]
fn solve_homography<'py>(
    py: Python<'py>,
    source: &Bound<'py, PyAny>,
    destination: &Bound<'py, PyAny>,
    weights: Option<&Bound<'py, PyAny>>,
) -> PyResult<Option<Bound<'py, PyAny>>> {
    let src = extract_points_2d(source)?;
    let dst = extract_points_2d(destination)?;
    let ws = match weights {
        Some(w) if !w.is_none() => Some(extract_f64_1d(w)?),
        _ => None,
    };
    match solve_homography_core(&src, &dst, ws.as_deref()) {
        Some(m) => Ok(Some(mat3x3_to_numpy(py, m)?)),
        None => Ok(None),
    }
}

#[pyfunction]
fn solve_robust_homography<'py>(
    py: Python<'py>,
    source: &Bound<'py, PyAny>,
    destination: &Bound<'py, PyAny>,
) -> PyResult<Option<Bound<'py, PyAny>>> {
    let src = extract_points_2d(source)?;
    let dst = extract_points_2d(destination)?;
    let mut rbuf = Vec::new();
    let mut wbuf = Vec::new();
    match solve_robust_homography_core(&src, &dst, &mut rbuf, &mut wbuf) {
        Some(m) => Ok(Some(mat3x3_to_numpy(py, m)?)),
        None => Ok(None),
    }
}

#[pyfunction]
fn homography_apply<'py>(
    py: Python<'py>,
    matrix: &Bound<'py, PyAny>,
    points: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    let m_flat = extract_f64_1d(matrix)?;
    if m_flat.len() != 9 {
        return Err(PyValueError::new_err("homography matrix must have 9 elements"));
    }
    let m = [
        [m_flat[0], m_flat[1], m_flat[2]],
        [m_flat[3], m_flat[4], m_flat[5]],
        [m_flat[6], m_flat[7], m_flat[8]],
    ];
    let pts = extract_points_2d(points)?;
    let n = pts.len();
    let np = py.import("numpy")?;
    if n == 0 {
        return np.call_method1("empty", ((0, 2), np.getattr("float64")?));
    }
    let mut out = Vec::<f64>::with_capacity(n * 2);
    for p in &pts {
        let mp = apply_point(&m, *p);
        out.push(mp[0]);
        out.push(mp[1]);
    }
    let bytes = unsafe { std::slice::from_raw_parts(out.as_ptr() as *const u8, out.len() * 8) };
    let py_bytes = PyBytes::new(py, bytes);
    let arr = np.call_method1("frombuffer", (py_bytes, np.getattr("float64")?))?;
    arr.call_method1("reshape", ((n, 2),))?.call_method0("copy")
}

#[pyfunction]
fn solve_similarity_transform<'py>(
    py: Python<'py>,
    source: &Bound<'py, PyAny>,
    destination: &Bound<'py, PyAny>,
) -> PyResult<Option<Bound<'py, PyAny>>> {
    let src = extract_points_2d(source)?;
    let dst = extract_points_2d(destination)?;
    let n = src.len();
    if n != dst.len() || n < 2 {
        return Ok(None);
    }
    let inv_n = 1.0 / (n as f64);
    let (mut sx, mut sy, mut dx, mut dy) = (0.0, 0.0, 0.0, 0.0);
    for i in 0..n {
        sx += src[i][0];
        sy += src[i][1];
        dx += dst[i][0];
        dy += dst[i][1];
    }
    let smx = sx * inv_n;
    let smy = sy * inv_n;
    let dmx = dx * inv_n;
    let dmy = dy * inv_n;

    let (mut num_re, mut num_im, mut denom) = (0.0, 0.0, 0.0);
    for i in 0..n {
        let px = src[i][0] - smx;
        let py_ = src[i][1] - smy;
        let qx = dst[i][0] - dmx;
        let qy = dst[i][1] - dmy;
        num_re += qx * px + qy * py_;
        num_im += qy * px - qx * py_;
        denom += px * px + py_ * py_;
    }
    if denom <= 0.0 || !denom.is_finite() {
        return Ok(None);
    }
    let sc = num_re / denom;
    let ss = num_im / denom;
    let a = sc;
    let b = ss;
    let c = -ss;
    let d = sc;
    let tx = dmx - (a * smx + c * smy);
    let ty = dmy - (b * smx + d * smy);
    let flat: [f64; 6] = [a, c, tx, b, d, ty];
    let bytes = unsafe { std::slice::from_raw_parts(flat.as_ptr() as *const u8, 6 * 8) };
    let py_bytes = PyBytes::new(py, bytes);
    let np = py.import("numpy")?;
    let arr = np.call_method1("frombuffer", (py_bytes, np.getattr("float64")?))?;
    Ok(Some(
        arr.call_method1("reshape", ((2, 3),))?.call_method0("copy")?,
    ))
}

// ---------------------------------------------------------------------------
// Full rolling-window planar evaluation (replaces ~88% of liveness CPU!)
// ---------------------------------------------------------------------------

// Region indices in ALL_REGIONS order:
// 0=LEFT_EYE, 1=RIGHT_EYE, 2=LEFT_EYEBROW, 3=RIGHT_EYEBROW,
// 4=NOSE, 5=NOSE_CREST, 6=OUTER_LIPS, 7=INNER_LIPS, 8=FACE_CONTOUR, 9=MEDIAN_LINE
const FIT_INDICES: [usize; 5] = [0, 1, 2, 3, 6];
const PROBE_INDICES: [usize; 3] = [4, 5, 9];
const EYE_INDICES: [usize; 2] = [0, 1];

struct FrameRegions {
    regions: [Vec<[f64; 2]>; 10],
    iod: Option<f64>,
    reliable: bool,
    yaw: Option<f64>,
}

fn weighted_median(values: &[f64], weights: &[f64]) -> Option<f64> {
    if values.is_empty() || values.len() != weights.len() {
        return None;
    }
    let mut pairs: Vec<(f64, f64)> = values
        .iter()
        .copied()
        .zip(weights.iter().copied())
        .collect();
    pairs.sort_by(|a, b| a.0.total_cmp(&b.0));
    let total: f64 = pairs.iter().map(|(_, w)| *w).sum();
    if total <= 0.0 {
        let mut copy = values.to_vec();
        return Some(median_slice(&mut copy));
    }
    let half = total * 0.5;
    let mut acc = 0.0;
    for (v, w) in &pairs {
        acc += *w;
        if acc >= half {
            return Some(*v);
        }
    }
    pairs.last().map(|(v, _)| *v)
}

fn centroid_2d(pts: &[[f64; 2]]) -> Option<[f64; 2]> {
    if pts.is_empty() {
        return None;
    }
    let mut sx = 0.0;
    let mut sy = 0.0;
    for p in pts {
        sx += p[0];
        sy += p[1];
    }
    let inv = 1.0 / (pts.len() as f64);
    Some([sx * inv, sy * inv])
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn evaluate_planar_window<'py>(
    py: Python<'py>,
    window_regions: &Bound<'py, PyList>,
    iods: &Bound<'py, PyList>,
    reliables: &Bound<'py, PyList>,
    yaws: &Bound<'py, PyList>,
    excess_floor: f64,
    excess_ceiling: f64,
    coherence_floor: f64,
    motion_gate: f64,
    min_yaw_range_degrees: f64,
) -> PyResult<Bound<'py, PyTuple>> {
    let count = window_regions.len();
    let diagnostics = PyDict::new(py);

    if count == 0 {
        return PyTuple::new(
            py,
            &[
                0.0_f64.into_pyobject(py)?.into_any(),
                0.0_f64.into_pyobject(py)?.into_any(),
                0usize.into_pyobject(py)?.into_any(),
                0usize.into_pyobject(py)?.into_any(),
                py.None().into_bound(py),
                py.None().into_bound(py),
                py.None().into_bound(py),
                py.None().into_bound(py),
                py.None().into_bound(py),
                diagnostics.into_any(),
            ],
        );
    }

    // Extract frames once (only the 10 small region arrays per frame).
    let mut frames = Vec::<FrameRegions>::with_capacity(count);
    for idx in 0..count {
        let reg_tuple = window_regions.get_item(idx)?;
        let mut regs: [Vec<[f64; 2]>; 10] = Default::default();
        for (r, slot) in regs.iter_mut().enumerate() {
            let item = reg_tuple.get_item(r)?;
            *slot = extract_points_2d_fast(&item)?;
        }
        let iod_item = iods.get_item(idx)?;
        let iod: Option<f64> = if iod_item.is_none() {
            None
        } else {
            Some(iod_item.extract::<f64>()?)
        };
        let reliable: bool = reliables.get_item(idx)?.extract()?;
        let yaw_item = yaws.get_item(idx)?;
        let yaw: Option<f64> = if yaw_item.is_none() {
            None
        } else {
            Some(yaw_item.extract::<f64>()?)
        };
        frames.push(FrameRegions {
            regions: regs,
            iod,
            reliable,
            yaw,
        });
    }

    // Diagnostic ratios from the last frame (matches planar._diagnostic_ratios).
    let last = &frames[count - 1];
    let has_any_lm = last.regions.iter().any(|r| !r.is_empty());
    if has_any_lm {
        if let Some(iod) = last.iod {
            if iod > 0.0 {
                diagnostics.set_item("interocular", iod)?;
            }
        }
        let mut min_x = f64::INFINITY;
        let mut max_x = f64::NEG_INFINITY;
        let mut min_y = f64::INFINITY;
        let mut max_y = f64::NEG_INFINITY;
        for reg in &last.regions {
            for p in reg {
                if p[0] < min_x {
                    min_x = p[0];
                }
                if p[0] > max_x {
                    max_x = p[0];
                }
                if p[1] < min_y {
                    min_y = p[1];
                }
                if p[1] > max_y {
                    max_y = p[1];
                }
            }
        }
        let face_width = max_x - min_x;
        let face_height = max_y - min_y;
        if face_width > 0.0 {
            if let Some(iod) = last.iod {
                if iod > 0.0 {
                    diagnostics.set_item("eye / faceW", iod / face_width)?;
                }
            }
        }
        let left = centroid_2d(&last.regions[0]);
        let right = centroid_2d(&last.regions[1]);
        let nose = centroid_2d(&last.regions[4]);
        let lips = &last.regions[6];
        if face_height > 0.0 {
            if let (Some(l), Some(r), Some(n)) = (left, right, nose) {
                let eye_mid = [0.5 * (l[0] + r[0]), 0.5 * (l[1] + r[1])];
                diagnostics.set_item(
                    "nose-eye / faceH",
                    (n[0] - eye_mid[0]).hypot(n[1] - eye_mid[1]) / face_height,
                )?;
                if let Some(mouth) = centroid_2d(lips) {
                    let nose_mouth = (mouth[0] - n[0]).hypot(mouth[1] - n[1]);
                    diagnostics.set_item("nose-mouth / faceH", nose_mouth / face_height)?;
                    if face_width > 0.0 {
                        let mut lx_min = f64::INFINITY;
                        let mut lx_max = f64::NEG_INFINITY;
                        for p in lips {
                            if p[0] < lx_min {
                                lx_min = p[0];
                            }
                            if p[0] > lx_max {
                                lx_max = p[0];
                            }
                        }
                        diagnostics.set_item("mouthW / faceW", (lx_max - lx_min) / face_width)?;
                    }
                    if nose_mouth > 0.0 {
                        if let Some(iod) = last.iod {
                            diagnostics.set_item("eye / nose-mouth", iod / nose_mouth)?;
                        }
                    }
                }
            }
        }
    }

    if count < 3 {
        return PyTuple::new(
            py,
            &[
                0.0_f64.into_pyobject(py)?.into_any(),
                0.0_f64.into_pyobject(py)?.into_any(),
                0usize.into_pyobject(py)?.into_any(),
                0usize.into_pyobject(py)?.into_any(),
                py.None().into_bound(py),
                py.None().into_bound(py),
                py.None().into_bound(py),
                py.None().into_bound(py),
                py.None().into_bound(py),
                diagnostics.into_any(),
            ],
        );
    }

    // Yaw range gate
    let mut yaw_count = 0usize;
    let mut yaw_min = f64::INFINITY;
    let mut yaw_max = f64::NEG_INFINITY;
    for f in &frames {
        if let Some(y) = f.yaw {
            let deg = y.to_degrees();
            yaw_count += 1;
            if deg < yaw_min {
                yaw_min = deg;
            }
            if deg > yaw_max {
                yaw_max = deg;
            }
        }
    }
    let yaw_range = if yaw_count >= 3 {
        Some(yaw_max - yaw_min)
    } else {
        None
    };
    let yaw_gate_ok = yaw_range.unwrap_or(0.0) >= min_yaw_range_degrees;
    if let Some(yr) = yaw_range {
        diagnostics.set_item("yaw range (deg)", yr)?;
    }

    // Build pair indices (matches planar._pair_indices)
    let mut pair_indices = Vec::<(usize, usize, f64)>::with_capacity(count * 2);
    for i in 0..(count - 1) {
        pair_indices.push((i, i + 1, 1.0));
    }
    if count > 4 {
        let half = (count / 2).max(2);
        for i in 0..(count - half) {
            pair_indices.push((i, i + half, 2.0));
        }
    }
    if count > 2 {
        pair_indices.push((0, count - 1, 3.0));
    }

    // Reusable scratch vectors (zero allocations inside the pair loop)
    let mut fit_src = Vec::<[f64; 2]>::with_capacity(80);
    let mut fit_dst = Vec::<[f64; 2]>::with_capacity(80);
    let mut probe_src = Vec::<[f64; 2]>::with_capacity(24);
    let mut probe_dst = Vec::<[f64; 2]>::with_capacity(24);
    let mut eye_src = Vec::<[f64; 2]>::with_capacity(32);
    let mut eye_dst = Vec::<[f64; 2]>::with_capacity(32);
    let mut rbuf = Vec::<f64>::with_capacity(80);
    let mut wbuf = Vec::<f64>::with_capacity(80);
    let mut probe_mags = Vec::<f64>::with_capacity(24);
    let mut noise_mags = Vec::<f64>::with_capacity(80);

    let mut excesses = Vec::<f64>::with_capacity(pair_indices.len());
    let mut coherences = Vec::<f64>::with_capacity(pair_indices.len());
    let mut motions = Vec::<f64>::with_capacity(pair_indices.len());
    let mut fit_residuals = Vec::<f64>::with_capacity(pair_indices.len());
    let mut probe_residuals = Vec::<f64>::with_capacity(pair_indices.len());
    let mut weights = Vec::<f64>::with_capacity(pair_indices.len());
    let mut rejected = 0usize;

    for (i, j, weight) in pair_indices {
        let a = &frames[i];
        let b = &frames[j];
        if !(a.reliable && b.reliable) {
            rejected += 1;
            continue;
        }
        let iod = match b.iod {
            Some(v) if v > 0.0 => v,
            _ => {
                rejected += 1;
                continue;
            }
        };
        let inv_iod = 1.0 / iod;

        fit_src.clear();
        fit_dst.clear();
        for &r in &FIT_INDICES {
            let pa = &a.regions[r];
            let pb = &b.regions[r];
            if !pa.is_empty() && pa.len() == pb.len() {
                fit_src.extend_from_slice(pa);
                fit_dst.extend_from_slice(pb);
            }
        }
        probe_src.clear();
        probe_dst.clear();
        for &r in &PROBE_INDICES {
            let pa = &a.regions[r];
            let pb = &b.regions[r];
            if !pa.is_empty() && pa.len() == pb.len() {
                probe_src.extend_from_slice(pa);
                probe_dst.extend_from_slice(pb);
            }
        }
        if fit_src.len() < 6 || probe_src.len() < 2 {
            rejected += 1;
            continue;
        }

        let Some(h) = solve_robust_homography_core(&fit_src, &fit_dst, &mut rbuf, &mut wbuf) else {
            rejected += 1;
            continue;
        };

        // Probe vectors & magnitudes
        probe_mags.clear();
        let mut mean_vx = 0.0;
        let mut mean_vy = 0.0;
        let mut sum_probe_mag = 0.0;
        for k in 0..probe_src.len() {
            let mapped = apply_point(&h, probe_src[k]);
            let vx = (probe_dst[k][0] - mapped[0]) * inv_iod;
            let vy = (probe_dst[k][1] - mapped[1]) * inv_iod;
            mean_vx += vx;
            mean_vy += vy;
            let mag = vx.hypot(vy);
            sum_probe_mag += mag;
            probe_mags.push(mag);
        }
        let inv_p = 1.0 / (probe_src.len() as f64);
        mean_vx *= inv_p;
        mean_vy *= inv_p;
        let mean_mag = sum_probe_mag * inv_p;
        let coherence = if mean_mag > 1e-8 {
            mean_vx.hypot(mean_vy) / mean_mag
        } else {
            0.0
        };

        // Noise magnitudes: eyes if >= 2 matched eye points, else fit set
        eye_src.clear();
        eye_dst.clear();
        for &r in &EYE_INDICES {
            let pa = &a.regions[r];
            let pb = &b.regions[r];
            if !pa.is_empty() && pa.len() == pb.len() {
                eye_src.extend_from_slice(pa);
                eye_dst.extend_from_slice(pb);
            }
        }
        noise_mags.clear();
        let (nsrc, ndst) = if eye_src.len() >= 2 {
            (&eye_src, &eye_dst)
        } else {
            (&fit_src, &fit_dst)
        };
        for k in 0..nsrc.len() {
            let mapped = apply_point(&h, nsrc[k]);
            let dx = (ndst[k][0] - mapped[0]) * inv_iod;
            let dy = (ndst[k][1] - mapped[1]) * inv_iod;
            noise_mags.push(dx.hypot(dy));
        }

        let fit_res = median_slice(&mut noise_mags);
        let probe_res = median_slice(&mut probe_mags);
        let denom_res = if fit_res > 0.002 { fit_res } else { 0.002 };
        let excess = probe_res / denom_res;

        let mut motion_sum = 0.0;
        for k in 0..fit_src.len() {
            motion_sum += (fit_dst[k][0] - fit_src[k][0]).hypot(fit_dst[k][1] - fit_src[k][1]);
        }
        let motion = motion_sum / ((fit_src.len() as f64) * iod);

        if motion < motion_gate {
            continue;
        }
        excesses.push(excess);
        coherences.push(coherence);
        motions.push(motion);
        fit_residuals.push(fit_res);
        probe_residuals.push(probe_res);
        weights.push(weight);
    }

    let pairs_analyzed = excesses.len();
    let median_fit = if fit_residuals.is_empty() {
        None
    } else {
        Some(median_slice(&mut fit_residuals))
    };
    let median_probe = if probe_residuals.is_empty() {
        None
    } else {
        Some(median_slice(&mut probe_residuals))
    };
    let excess_val = weighted_median(&excesses, &weights);
    let coherence_val = weighted_median(&coherences, &weights);
    let motion_val = if motions.is_empty() {
        None
    } else {
        Some(motions.iter().sum::<f64>() / (motions.len() as f64))
    };

    let mut planar_score = 0.0;
    let mut planar_confidence = 0.0;
    if yaw_gate_ok && pairs_analyzed >= 2 {
        if let (Some(ex), Some(coh)) = (excess_val, coherence_val) {
            let coh_denom = (1.0 - coherence_floor).max(0.01);
            let coherence_factor = clamp_f64((coh - coherence_floor) / coh_denom, 0.0, 1.0);
            let ex_denom = (excess_ceiling - excess_floor).max(0.01);
            let excess_score = clamp_f64((ex - excess_floor) / ex_denom, 0.0, 1.0);
            planar_score = excess_score * (0.35 + 0.65 * coherence_factor);
            planar_confidence =
                clamp_f64((pairs_analyzed as f64) / 6.0, 0.0, 1.0) * (0.5 + 0.5 * coherence_factor);
        }
    }

    let opt_f64 = |v: Option<f64>| -> PyResult<Bound<'py, PyAny>> {
        match v {
            Some(x) => Ok(x.into_pyobject(py)?.into_any()),
            None => Ok(py.None().into_bound(py)),
        }
    };

    PyTuple::new(
        py,
        &[
            planar_score.into_pyobject(py)?.into_any(),
            planar_confidence.into_pyobject(py)?.into_any(),
            pairs_analyzed.into_pyobject(py)?.into_any(),
            rejected.into_pyobject(py)?.into_any(),
            opt_f64(median_fit)?,
            opt_f64(median_probe)?,
            opt_f64(excess_val)?,
            opt_f64(coherence_val)?,
            opt_f64(motion_val)?,
            diagnostics.into_any(),
        ],
    )
}

// ---------------------------------------------------------------------------
// Zero-copy fused glare extraction (handles strided RGB crops directly!)
// ---------------------------------------------------------------------------

#[pyfunction]
fn glare_extract(face_crop: &Bound<'_, PyAny>) -> PyResult<Option<(f64, f64, f64)>> {
    let Ok(buf) = PyBuffer::<u8>::get(face_crop) else {
        return Ok(None);
    };
    let shape = buf.shape();
    if shape.len() != 3 || shape[2] < 3 {
        return Ok(None);
    }
    let height = shape[0];
    let width = shape[1];
    if height == 0 || width == 0 {
        return Ok(None);
    }
    let strides = buf.strides();
    let s0 = strides[0];
    let s1 = strides[1];
    let s2 = strides[2];
    let base = buf.buf_ptr() as *const u8;

    let mut counts = [0u32; 64];
    let mut specular_total = 0u64;

    // Fast path when pixels are tightly packed RGB/RGBA along rows (common case even for slices!)
    if s2 == 1 && (s1 == 3 || s1 == 4) {
        let step = s1 as usize;
        for y in 0..height {
            let gy = ((y * 8) / height).min(7);
            let gy_base = gy * 8;
            let row = unsafe { std::slice::from_raw_parts(base.offset(y as isize * s0), width * step) };
            for x in 0..width {
                let off = x * step;
                let r = row[off] as f32;
                let g = row[off + 1] as f32;
                let b = row[off + 2] as f32;
                let luma = 0.299_f32 * r + 0.587_f32 * g + 0.114_f32 * b;
                if luma >= 235.0_f32 {
                    let cb_off = -0.168736_f32 * r - 0.331264_f32 * g + 0.5_f32 * b;
                    let cr_off = 0.5_f32 * r - 0.418688_f32 * g - 0.081312_f32 * b;
                    if cb_off.abs() <= 10.0_f32 && cr_off.abs() <= 10.0_f32 {
                        specular_total += 1;
                        let gx = ((x * 8) / width).min(7);
                        counts[gy_base + gx] += 1;
                    }
                }
            }
        }
    } else {
        unsafe {
            for y in 0..height {
                let gy = ((y * 8) / height).min(7);
                let gy_base = gy * 8;
                let row_ptr = base.offset(y as isize * s0);
                for x in 0..width {
                    let px = row_ptr.offset(x as isize * s1);
                    let r = *px as f32;
                    let g = *px.offset(s2) as f32;
                    let b = *px.offset(s2 * 2) as f32;
                    let luma = 0.299_f32 * r + 0.587_f32 * g + 0.114_f32 * b;
                    if luma >= 235.0_f32 {
                        let cb_off = -0.168736_f32 * r - 0.331264_f32 * g + 0.5_f32 * b;
                        let cr_off = 0.5_f32 * r - 0.418688_f32 * g - 0.081312_f32 * b;
                        if cb_off.abs() <= 10.0_f32 && cr_off.abs() <= 10.0_f32 {
                            specular_total += 1;
                            let gx = ((x * 8) / width).min(7);
                            counts[gy_base + gx] += 1;
                        }
                    }
                }
            }
        }
    }

    let total_px = (height * width) as f64;
    let specular_fraction = (specular_total as f64) / total_px;
    let cluster_ratio = if specular_total > 0 {
        let max_cell = counts.iter().copied().max().unwrap_or(0) as f64;
        max_cell / (specular_total as f64)
    } else {
        0.0
    };
    Ok(Some((width as f64, specular_fraction, cluster_ratio)))
}

// ---------------------------------------------------------------------------
// Bezel quad checks (zero-copy edge map sampling)
// ---------------------------------------------------------------------------

#[pyfunction]
fn bezel_corner_angles_ok(quad: &Bound<'_, PyAny>, tolerance_degrees: f64) -> PyResult<bool> {
    let pts = extract_points_2d(quad)?;
    if pts.len() != 4 {
        return Ok(false);
    }
    for i in 0..4 {
        let prev = pts[(i + 3) % 4];
        let here = pts[i];
        let next = pts[(i + 1) % 4];
        let v1x = prev[0] - here[0];
        let v1y = prev[1] - here[1];
        let v2x = next[0] - here[0];
        let v2y = next[1] - here[1];
        let n1 = v1x.hypot(v1y);
        let n2 = v2x.hypot(v2y);
        if n1 <= 1e-6 || n2 <= 1e-6 {
            return Ok(false);
        }
        let cos = clamp_f64((v1x * v2x + v1y * v2y) / (n1 * n2), -1.0, 1.0);
        let angle = cos.acos().to_degrees();
        if (angle - 90.0).abs() > tolerance_degrees {
            return Ok(false);
        }
    }
    Ok(true)
}

#[pyfunction]
fn bezel_edge_support(quad: &Bound<'_, PyAny>, edges: &Bound<'_, PyAny>) -> PyResult<f64> {
    let pts = extract_points_2d(quad)?;
    if pts.len() != 4 {
        return Ok(0.0);
    }
    let buf = PyBuffer::<u8>::get(edges)?;
    let shape = buf.shape();
    if shape.len() < 2 || shape[0] == 0 || shape[1] == 0 {
        return Ok(0.0);
    }
    let height = shape[0] as isize;
    let width = shape[1] as isize;
    let s0 = buf.strides()[0];
    let s1 = buf.strides()[1];
    let base = buf.buf_ptr() as *const u8;

    let mut hits = 0usize;
    let mut total = 0usize;

    unsafe {
        for i in 0..4 {
            let a = pts[i];
            let b = pts[(i + 1) % 4];
            let dx = b[0] - a[0];
            let dy = b[1] - a[1];
            let length = dx.hypot(dy);
            let steps = (length as isize).max(1) as usize;
            let denom = if steps > 1 { (steps - 1) as f64 } else { 1.0 };

            for k in 0..steps {
                let t = if steps > 1 { (k as f64) / denom } else { 0.0 };
                let x = ((a[0] + dx * t) as isize).clamp(0, width - 1);
                let y = ((a[1] + dy * t) as isize).clamp(0, height - 1);
                let ym = (y - 1).max(0);
                let yp = (y + 1).min(height - 1);
                let hit = *base.offset(ym * s0 + x * s1) != 0
                    || *base.offset(y * s0 + x * s1) != 0
                    || *base.offset(yp * s0 + x * s1) != 0;
                if hit {
                    hits += 1;
                }
            }
            total += steps;
        }
    }

    Ok(if total > 0 {
        (hits as f64) / (total as f64)
    } else {
        0.0
    })
}

#[pymodule]
fn _fast_native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(solve_homography, m)?)?;
    m.add_function(wrap_pyfunction!(solve_robust_homography, m)?)?;
    m.add_function(wrap_pyfunction!(homography_apply, m)?)?;
    m.add_function(wrap_pyfunction!(solve_similarity_transform, m)?)?;
    m.add_function(wrap_pyfunction!(evaluate_planar_window, m)?)?;
    m.add_function(wrap_pyfunction!(glare_extract, m)?)?;
    m.add_function(wrap_pyfunction!(bezel_corner_angles_ok, m)?)?;
    m.add_function(wrap_pyfunction!(bezel_edge_support, m)?)?;
    Ok(())
}
