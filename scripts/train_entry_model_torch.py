"""
PyTorch 기반 진입 품질 예측 모델 학습 스크립트
- 순전파/역전파/체인룰을 활용한 MLP
- Focal Loss (클래스 불균형 대응)
- Mixup Augmentation (소규모 데이터 증강)
- EWC 지원 (연속학습 시 catastrophic forgetting 방지)
- sklearn 호환 래퍼 (기존 AIGatePredictor 그대로 사용 가능)
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import pickle
import time
from pathlib import Path
from typing import Any

import numpy as np

try:
    import torch
    import torch.nn as nn
    import torch.optim as optim
    from torch.utils.data import DataLoader, TensorDataset, WeightedRandomSampler
    from sklearn.preprocessing import StandardScaler
    from sklearn.metrics import roc_auc_score, accuracy_score
    from sklearn.feature_extraction import DictVectorizer
except ImportError as e:
    raise SystemExit(f"의존성 미설치: {e}\npip install torch scikit-learn numpy")


# ── 1. 모델 아키텍처 ──────────────────────────────────────────────────

class ResidualBlock(nn.Module):
    """잔차 연결이 있는 블록 (역전파 gradient flow 개선)"""
    def __init__(self, dim: int, dropout: float = 0.3):
        super().__init__()
        self.block = nn.Sequential(
            nn.Linear(dim, dim),
            nn.BatchNorm1d(dim),
            nn.GELU(),
            nn.Dropout(dropout),
            nn.Linear(dim, dim),
            nn.BatchNorm1d(dim),
        )
        self.act = nn.GELU()

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        # 순전파: x → block(x) + x (잔차 연결)
        # 역전파: 체인룰로 gradient가 잔차 경로를 통해 흐름 (vanishing gradient 방지)
        return self.act(self.block(x) + x)


class EntryMLP(nn.Module):
    """
    진입 품질 예측 MLP
    - 입력층 → 프로젝션 → 잔차 블록 → 출력층
    - BatchNorm: 배치 정규화로 학습 안정화
    - Dropout: 과적합 방지
    """
    def __init__(
        self,
        input_dim: int,
        hidden_dim: int = 64,
        n_residual: int = 3,
        dropout: float = 0.35,
    ):
        super().__init__()
        self.input_proj = nn.Sequential(
            nn.Linear(input_dim, hidden_dim),
            nn.BatchNorm1d(hidden_dim),
            nn.GELU(),
            nn.Dropout(dropout * 0.5),
        )
        self.residual_blocks = nn.ModuleList(
            [ResidualBlock(hidden_dim, dropout) for _ in range(n_residual)]
        )
        self.head = nn.Sequential(
            nn.Linear(hidden_dim, hidden_dim // 2),
            nn.GELU(),
            nn.Dropout(dropout * 0.3),
            nn.Linear(hidden_dim // 2, 1),
        )
        self._init_weights()

    def _init_weights(self) -> None:
        for m in self.modules():
            if isinstance(m, nn.Linear):
                nn.init.kaiming_normal_(m.weight, nonlinearity="relu")
                if m.bias is not None:
                    nn.init.zeros_(m.bias)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        h = self.input_proj(x)          # 순전파: 입력 → 프로젝션
        for block in self.residual_blocks:
            h = block(h)                # 순전파: 잔차 블록들 통과
        return torch.sigmoid(self.head(h))  # 순전파: 출력 (확률값 0~1)

    def forward_logits(self, x: torch.Tensor) -> torch.Tensor:
        """Focal Loss 계산용 logits 반환"""
        h = self.input_proj(x)
        for block in self.residual_blocks:
            h = block(h)
        return self.head(h)  # sigmoid 미적용 logits


# ── 2. 손실 함수 ─────────────────────────────────────────────────────

class FocalLoss(nn.Module):
    """
    Focal Loss: 불균형 클래스 문제 해결
    - 쉬운 샘플(확신도 높음)의 loss 감소
    - 어려운 샘플(오분류 위험)에 집중
    - gamma=2: 표준 focal loss 설정
    """
    def __init__(self, gamma: float = 2.0, alpha: float = 0.25):
        super().__init__()
        self.gamma = gamma
        self.alpha = alpha

    def forward(
        self,
        logits: torch.Tensor,
        targets: torch.Tensor,
        sample_weight: torch.Tensor | None = None,
    ) -> torch.Tensor:
        bce = nn.functional.binary_cross_entropy_with_logits(
            logits, targets, reduction="none"
        )
        # 체인룰: d(FocalLoss)/d(logits) = d(FL)/d(p) * d(p)/d(logits)
        # p = sigmoid(logits), pt = p if y=1 else 1-p
        p = torch.sigmoid(logits)
        pt = torch.where(targets == 1, p, 1 - p)
        focal_weight = (1 - pt) ** self.gamma
        alpha_t = torch.where(targets == 1, self.alpha, 1 - self.alpha)
        loss = alpha_t * focal_weight * bce
        if sample_weight is not None:
            loss = loss * sample_weight
        return loss.mean()


# ── 3. EWC (Elastic Weight Consolidation) ────────────────────────────

class EWCRegularizer:
    """
    연속학습 시 이전 지식 보존
    - Fisher Information Matrix 계산
    - 중요 파라미터 변화에 페널티
    - 새 데이터에 적응하면서 이전 패턴 유지
    """
    def __init__(self, model: EntryMLP, dataloader: DataLoader, device: torch.device):
        self.device = device
        self.params = {n: p.clone().detach() for n, p in model.named_parameters() if p.requires_grad}
        self.fisher = self._compute_fisher(model, dataloader)

    def _compute_fisher(self, model: EntryMLP, dataloader: DataLoader) -> dict[str, torch.Tensor]:
        fisher: dict[str, torch.Tensor] = {
            n: torch.zeros_like(p)
            for n, p in model.named_parameters()
            if p.requires_grad
        }
        model.eval()
        n_samples = 0
        for X_batch, y_batch, _ in dataloader:
            X_batch, y_batch = X_batch.to(self.device), y_batch.to(self.device)
            model.zero_grad()
            logits = model.forward_logits(X_batch).squeeze(-1)
            # log-likelihood 기반 Fisher 근사
            log_prob = nn.functional.logsigmoid(logits) * y_batch + \
                       nn.functional.logsigmoid(-logits) * (1 - y_batch)
            (-log_prob.sum()).backward()
            for n, p in model.named_parameters():
                if p.requires_grad and p.grad is not None:
                    fisher[n] += p.grad.detach() ** 2
            n_samples += X_batch.size(0)
        for n in fisher:
            fisher[n] /= max(1, n_samples)
        return fisher

    def penalty(self, model: EntryMLP) -> torch.Tensor:
        """EWC 페널티: 중요 파라미터의 변화량"""
        loss = torch.tensor(0.0, device=self.device)
        for n, p in model.named_parameters():
            if n in self.fisher:
                # 체인룰: EWC 페널티 gradient = Fisher * (현재 w - 이전 w)
                loss += (self.fisher[n] * (p - self.params[n]) ** 2).sum()
        return loss * 0.5


# ── 4. Mixup 데이터 증강 ─────────────────────────────────────────────

def mixup_batch(
    X: torch.Tensor,
    y: torch.Tensor,
    w: torch.Tensor,
    alpha: float = 0.2,
) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
    """
    Mixup: 두 샘플의 선형 보간으로 새 샘플 생성
    - 소규모 실거래 데이터 증강에 효과적
    - lambda ~ Beta(alpha, alpha) 분포에서 샘플링
    """
    if alpha <= 0 or X.size(0) < 2:
        return X, y, w
    lam = float(np.random.beta(alpha, alpha))
    idx = torch.randperm(X.size(0))
    X_mix = lam * X + (1 - lam) * X[idx]
    y_mix = lam * y + (1 - lam) * y[idx]
    w_mix = lam * w + (1 - lam) * w[idx]
    return X_mix, y_mix, w_mix


# ── 5. sklearn 호환 래퍼 ─────────────────────────────────────────────

class TorchEntryPredictor:
    """
    기존 AIGatePredictor와 100% 호환되는 PyTorch 모델 래퍼
    - predict_proba(X) → [[1-p, p], ...] 형태 반환
    - pickle 직렬화 가능 (기존 .pkl 인프라 유지)
    """
    def __init__(
        self,
        model: EntryMLP,
        vectorizer: DictVectorizer,
        scaler: StandardScaler,
        device: torch.device,
        feature_names: list[str],
        recommended_threshold: float = 0.5,
        invert_score: bool = False,
    ):
        self.model = model
        self.vectorizer = vectorizer
        self.scaler = scaler
        self.device = device
        self.feature_names = feature_names
        self.recommended_threshold = recommended_threshold
        self.invert_score = invert_score
        # CPU로 이동 (직렬화 호환)
        self.model = self.model.cpu()

    def predict_proba(self, X: Any) -> np.ndarray:
        """
        sklearn DictVectorizer 출력 X (sparse matrix) → 확률 배열 반환
        AIGatePredictor의 model.predict_proba(X)[0, 1] 호환
        """
        self.model.eval()
        if hasattr(X, "toarray"):
            X_dense = X.toarray().astype(np.float32)
        else:
            X_dense = np.asarray(X, dtype=np.float32)
        X_scaled = self.scaler.transform(X_dense).astype(np.float32)
        tensor = torch.from_numpy(X_scaled)
        with torch.no_grad():
            prob = self.model(tensor).squeeze(-1).numpy()
        if prob.ndim == 0:
            prob = prob.reshape(1)
        # [[1-p, p]] 형태 (sklearn predict_proba 호환)
        return np.column_stack([1 - prob, prob])

    def __getstate__(self) -> dict:
        """pickle 직렬화: state_dict 저장"""
        state = self.__dict__.copy()
        state["_model_state"] = self.model.state_dict()
        state["_model_config"] = {
            "input_dim": list(self.model.input_proj.children())[0].in_features,
            "hidden_dim": list(self.model.input_proj.children())[0].out_features,
            "n_residual": len(self.model.residual_blocks),
        }
        state["model"] = None  # nn.Module 직렬화 제외
        return state

    def __setstate__(self, state: dict) -> None:
        """pickle 역직렬화: state_dict로 모델 재구성"""
        cfg = state.pop("_model_config")
        sd = state.pop("_model_state")
        self.__dict__.update(state)
        self.model = EntryMLP(
            input_dim=cfg["input_dim"],
            hidden_dim=cfg["hidden_dim"],
            n_residual=cfg["n_residual"],
        )
        self.model.load_state_dict(sd)
        self.model.eval()


# ── 6. 학습 루프 ─────────────────────────────────────────────────────

def _to_float(v: Any) -> float | None:
    try:
        if v in (None, "", "None"):
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def _to_int(v: Any) -> int | None:
    f = _to_float(v)
    return int(f) if f is not None else None


def _build_features(row: dict) -> dict[str, float]:
    """CSV row → feature dict 변환 (train_entry_model.py와 동일 피처셋)"""
    hour = _to_float(row.get("entry_hour_kst")) or 0.0
    pa = _to_float(row.get("pa")) or 0.0
    obp = _to_float(row.get("obp")) or 0.0
    rvi = _to_float(row.get("rvi")) or 0.0
    trade_imb = _to_float(row.get("trade_imbalance")) or 0.0

    feat: dict[str, float] = {
        "rvi": rvi,
        "pa": pa,
        "obp": obp,
        "best_share": _to_float(row.get("best_share")) or 0.0,
        "spread_pct": _to_float(row.get("spread_pct")) or 0.0,
        "pullback_ratio": _to_float(row.get("pullback_ratio")) or 0.0,
        "chase_pct": _to_float(row.get("chase_pct")) or 0.0,
        "pct_change_60s": _to_float(row.get("pct_change_60s")) or 0.0,
        "trade_imbalance": trade_imb,
        "trade_imbalance_raw": _to_float(row.get("trade_imbalance_raw")) or 0.0,
        "entry_hour_kst": hour,
        "near_spike_age_sec": _to_float(row.get("near_spike_age_sec")) or 0.0,
        "pre_skip_120s": _to_float(row.get("pre_skip_120s")) or 0.0,
        "pre_skip_rvi_low_120s": _to_float(row.get("pre_skip_rvi_low_120s")) or 0.0,
        "pre_skip_spread_high_120s": _to_float(row.get("pre_skip_spread_high_120s")) or 0.0,
        "minutes_since_last_entry_market": _to_float(row.get("minutes_since_last_entry_market")) or 0.0,
        "confirm_rvi_required": _to_float(row.get("confirm_rvi_required")) or 0.0,
        "intra_rvi": _to_float(row.get("intra_rvi")) or 0.0,
        "intra_rvi_projected": _to_float(row.get("intra_rvi_projected")) or 0.0,
        "rvi_ladder_stage": _to_float(row.get("rvi_ladder_stage")) or 0.0,
        "rvi_ladder_prev_mult": _to_float(row.get("rvi_ladder_prev_mult")) or 0.0,
        "rvi_ladder_required_mult": _to_float(row.get("rvi_ladder_required_mult")) or 0.0,
        "rvi_ladder_pass": _to_float(row.get("rvi_ladder_pass")) or 0.0,
        "rvi_ladder_triggered": _to_float(row.get("rvi_ladder_triggered")) or 0.0,
        "__label_net_pnl_krw": _to_float(row.get("label_net_pnl_krw")) or 0.0,
        "__label_sum_exit_pnl_pct": _to_float(row.get("label_sum_exit_pnl_pct")) or 0.0,
        # 파생 피처
        "hour_sin": math.sin(hour / 24.0 * 2.0 * math.pi),
        "hour_cos": math.cos(hour / 24.0 * 2.0 * math.pi),
        "rvi_x_obp": rvi * obp,
        "pa_x_obp": pa * obp,
        "imbalance_abs_diff_1": abs(trade_imb - 1.0),
        # one-hot
        "scenario_id=" + str(row.get("scenario_id", "S0_BASE")): 1.0,
        "entry_trigger=" + str(row.get("entry_trigger", "unknown")): 1.0,
        "zone=" + str(row.get("zone", "NONE")): 1.0,
    }
    return feat


def _load_dataset(
    path: Path,
    allowed_triggers: set[str],
    source_weight: float,
    apply_ev_filter: bool,
    filter_min_pct60: float | None,
    filter_max_imb: float | None,
    filter_min_pa: float | None,
) -> list[tuple[dict, int, float]]:
    rows = []
    with path.open("r", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            trig = str(row.get("entry_trigger", "unknown"))
            if allowed_triggers and trig not in allowed_triggers:
                continue
            label = _to_int(row.get("label_win"))
            if label is None:
                continue
            if apply_ev_filter:
                pct60 = _to_float(row.get("pct_change_60s"))
                imb = _to_float(row.get("trade_imbalance"))
                pa = _to_float(row.get("pa"))
                if filter_min_pct60 is not None and (pct60 is None or pct60 < filter_min_pct60):
                    continue
                if filter_max_imb is not None and (imb is None or imb > filter_max_imb):
                    continue
                if filter_min_pa is not None and (pa is None or pa < filter_min_pa):
                    continue
            feat = _build_features(row)
            pnl = _to_float(row.get("label_sum_exit_pnl_pct"))
            # EV 가중치: 큰 PnL 샘플에 높은 가중치 (중요 샘플 더 학습)
            ev_w = 1.0 + min(5.0, abs(pnl) * 30.0) if pnl is not None else 1.0
            rows.append((feat, label, source_weight * ev_w))
    return rows


def _evaluate(
    model: EntryMLP,
    X_test: torch.Tensor,
    y_test: np.ndarray,
    device: torch.device,
) -> dict[str, float]:
    model.eval()
    with torch.no_grad():
        prob = model(X_test.to(device)).squeeze(-1).cpu().numpy()
    try:
        auc = float(roc_auc_score(y_test, prob))
    except Exception:
        auc = 0.5
    pred = (prob >= 0.5).astype(int)
    acc = float(accuracy_score(y_test, pred))
    return {"auc": auc, "accuracy": acc, "prob": prob}


def _train(
    model: EntryMLP,
    X_train: torch.Tensor,
    y_train: torch.Tensor,
    w_train: torch.Tensor,
    X_test: torch.Tensor,
    y_test_np: np.ndarray,
    device: torch.device,
    epochs: int,
    lr: float,
    batch_size: int,
    ewc: EWCRegularizer | None = None,
    ewc_lambda: float = 400.0,
    mixup_alpha: float = 0.2,
    verbose: bool = True,
) -> dict[str, float]:
    model.to(device)
    X_train, y_train, w_train = X_train.to(device), y_train.to(device), w_train.to(device)

    focal = FocalLoss(gamma=2.0, alpha=0.25)
    optimizer = optim.AdamW(model.parameters(), lr=lr, weight_decay=1e-3)
    # Cosine Annealing: 학습률 코사인 감소 (수렴 안정성)
    scheduler = optim.lr_scheduler.CosineAnnealingLR(optimizer, T_max=epochs, eta_min=lr * 0.01)

    dataset = TensorDataset(X_train, y_train, w_train)
    # 클래스 불균형 대응 WeightedRandomSampler
    pos_count = float(y_train.sum().item())
    neg_count = float(len(y_train) - pos_count)
    class_w = torch.where(y_train == 1, neg_count / max(1, pos_count), torch.ones_like(y_train))
    sampler = WeightedRandomSampler(class_w.cpu(), num_samples=len(y_train), replacement=True)
    loader = DataLoader(dataset, batch_size=batch_size, sampler=sampler, drop_last=False)

    best_auc = 0.0
    best_state = None
    patience = max(10, epochs // 4)
    no_improve = 0

    for epoch in range(1, epochs + 1):
        model.train()
        total_loss = 0.0
        for X_b, y_b, w_b in loader:
            # Mixup 증강 (순전파 전 데이터 믹싱)
            X_b, y_b, w_b = mixup_batch(X_b, y_b, w_b, alpha=mixup_alpha)
            optimizer.zero_grad()
            # ── 순전파 (Forward Pass) ──
            logits = model.forward_logits(X_b).squeeze(-1)
            # ── 손실 계산 ──
            loss = focal(logits, y_b, w_b)
            # EWC 페널티 (연속학습 시 이전 지식 보존)
            if ewc is not None:
                loss = loss + ewc_lambda * ewc.penalty(model)
            # ── 역전파 (Backward Pass) + 체인룰 ──
            loss.backward()
            # Gradient clipping (폭발 방지)
            nn.utils.clip_grad_norm_(model.parameters(), max_norm=1.0)
            # ── 파라미터 업데이트 ──
            optimizer.step()
            total_loss += loss.item()
        scheduler.step()

        # 검증
        eval_res = _evaluate(model, X_test, y_test_np, device)
        if eval_res["auc"] > best_auc:
            best_auc = eval_res["auc"]
            best_state = {k: v.clone() for k, v in model.state_dict().items()}
            no_improve = 0
        else:
            no_improve += 1
        if verbose and epoch % max(1, epochs // 10) == 0:
            print(
                f"  epoch={epoch:3d}  loss={total_loss:.4f}  "
                f"auc={eval_res['auc']:.4f}  lr={scheduler.get_last_lr()[0]:.2e}"
            )
        if no_improve >= patience:
            if verbose:
                print(f"  early stop at epoch={epoch}")
            break

    if best_state is not None:
        model.load_state_dict(best_state)
    return {"best_auc": best_auc}


# ── 7. threshold 분석 ────────────────────────────────────────────────

def _analyze_thresholds(
    prob: np.ndarray,
    y_test: np.ndarray,
    net_pnl_arr: np.ndarray | None,
    min_coverage_pct: float,
    min_count: int,
) -> dict:
    # 실제 prob 분포에 맞는 동적 threshold 범위 생성
    p_min, p_max = float(prob.min()), float(prob.max())
    print(f"  prob_range=[{p_min:.4f}, {p_max:.4f}]  mean={prob.mean():.4f}")
    fixed = [0.10, 0.15, 0.20, 0.25, 0.30, 0.35, 0.40, 0.45, 0.48, 0.50, 0.52, 0.55, 0.57, 0.58, 0.60, 0.62, 0.65, 0.67, 0.70, 0.75]
    # prob 분포 내 percentile 기반 추가 threshold
    dynamic = [float(np.percentile(prob, p)) for p in [50, 60, 70, 80, 90, 95]]
    thresholds = sorted(set(fixed + dynamic))
    n_total = len(y_test)
    # 1단계: 양의 net_pnl + min_count 충족 → 그 중 최대 net 선택
    # 2단계: 없으면 min_count 충족 중 최대 net 선택 (fallback)
    best_t = 0.5
    best_net = float("-inf")
    best_t_fallback = 0.5
    best_net_fallback = float("-inf")
    rows = []
    for t in thresholds:
        mask = prob >= t
        n = int(mask.sum())
        if n == 0:
            print(f"threshold>={t:.2f}: n=0")
            continue
        wr = float(y_test[mask].mean())
        cov = n / n_total * 100
        net = float(net_pnl_arr[mask].sum()) if net_pnl_arr is not None else float("nan")
        rows.append({"t": t, "n": n, "cov": cov, "wr": wr, "net": net})
        print(f"threshold>={t:.2f}: n={n} coverage={cov:.1f}% win_rate={wr*100:.1f}% net_pnl_krw_sum={net:.1f}")
        if n >= min_count:
            # 양의 net이면 우선 후보
            if net > 0 and net > best_net:
                best_net = net
                best_t = t
            # fallback: min_count 충족 중 best net
            if net > best_net_fallback:
                best_net_fallback = net
                best_t_fallback = t
    # 양의 net 후보가 없으면 fallback 사용
    if best_net == float("-inf"):
        best_t = best_t_fallback
        best_net = best_net_fallback
    print(f"recommended_threshold={best_t} n={int((prob >= best_t).sum())} net_pnl_krw_sum={best_net:.3f}")
    return {"recommended_threshold": best_t, "rows": rows}


# ── 8. 메인 ──────────────────────────────────────────────────────────

def main() -> None:
    p = argparse.ArgumentParser(description="PyTorch MLP 진입 품질 모델 학습")
    p.add_argument("--dataset", type=Path, required=True)
    p.add_argument("--extra-dataset", type=Path, default=None)
    p.add_argument("--out-model", type=Path, required=True)
    p.add_argument("--out-report", type=Path, required=True)
    p.add_argument("--test-ratio", type=float, default=0.2)
    p.add_argument("--epochs", type=int, default=200)
    p.add_argument("--lr", type=float, default=5e-4)
    p.add_argument("--batch-size", type=int, default=64)
    p.add_argument("--hidden-dim", type=int, default=64)
    p.add_argument("--n-residual", type=int, default=3)
    p.add_argument("--dropout", type=float, default=0.35)
    p.add_argument("--mixup-alpha", type=float, default=0.2)
    p.add_argument("--weak-weight", type=float, default=0.15)
    p.add_argument("--allowed-triggers", type=str, default="pullback")
    p.add_argument("--filter-min-pct-change-60s", type=float, default=None)
    p.add_argument("--filter-max-trade-imbalance", type=float, default=None)
    p.add_argument("--filter-min-pa", type=float, default=None)
    p.add_argument("--min-coverage-pct", type=float, default=8.0)
    p.add_argument("--min-threshold-count", type=int, default=8)
    p.add_argument("--ewc-model", type=Path, default=None, help="연속학습 시 이전 모델 pkl 경로")
    p.add_argument("--ewc-lambda", type=float, default=400.0)
    p.add_argument("--device", type=str, default="cpu", choices=["cpu", "cuda", "mps"])
    args = p.parse_args()

    device = torch.device(args.device if torch.cuda.is_available() or args.device == "cpu" else "cpu")
    if args.device == "mps" and torch.backends.mps.is_available():
        device = torch.device("mps")
    print(f"device={device}")

    allowed_triggers = {t.strip() for t in args.allowed_triggers.split(",") if t.strip()}
    kw = dict(
        allowed_triggers=allowed_triggers,
        apply_ev_filter=True,
        filter_min_pct60=args.filter_min_pct_change_60s,
        filter_max_imb=args.filter_max_trade_imbalance,
        filter_min_pa=args.filter_min_pa,
    )

    real_rows = _load_dataset(args.dataset, source_weight=1.0, **kw)
    weak_rows = []
    if args.extra_dataset and args.extra_dataset.exists():
        weak_rows = _load_dataset(args.extra_dataset, source_weight=args.weak_weight,
                                   apply_ev_filter=False, **{k: v for k, v in kw.items() if k != "apply_ev_filter"})
        print(f"extra_dataset_loaded={args.extra_dataset}  weak={len(weak_rows)}")
    all_rows = real_rows + weak_rows
    if len(all_rows) < 25:
        raise SystemExit(f"샘플 부족: {len(all_rows)} (최소 25 필요)")

    rng = np.random.default_rng(42)
    idx = np.arange(len(all_rows)); rng.shuffle(idx)
    split = int(len(all_rows) * (1 - args.test_ratio))
    train_rows = [all_rows[i] for i in idx[:split]]
    test_rows = [all_rows[i] for i in idx[split:]]

    # DictVectorizer: 범주형 feature 처리 (one-hot)
    vec = DictVectorizer(sparse=True)
    X_train_raw = [
        {k: v for k, v in f.items() if isinstance(v, (int, float)) and not k.startswith("__")}
        for f, _, _ in train_rows
    ]
    X_test_raw = [
        {k: v for k, v in f.items() if isinstance(v, (int, float)) and not k.startswith("__")}
        for f, _, _ in test_rows
    ]
    vec.fit(X_train_raw + X_test_raw)
    X_train_sp = vec.transform(X_train_raw)
    X_test_sp = vec.transform(X_test_raw)

    # StandardScaler: 수치 정규화
    scaler = StandardScaler(with_mean=True, with_std=True)
    X_train_np = scaler.fit_transform(X_train_sp.toarray()).astype(np.float32)
    X_test_np = scaler.transform(X_test_sp.toarray()).astype(np.float32)

    y_train_np = np.array([y for _, y, _ in train_rows], dtype=np.float32)
    y_test_np = np.array([y for _, y, _ in test_rows], dtype=np.float32)
    w_train_np = np.array([w for _, _, w in train_rows], dtype=np.float32)

    X_train_t = torch.from_numpy(X_train_np)
    y_train_t = torch.from_numpy(y_train_np)
    w_train_t = torch.from_numpy(w_train_np)
    X_test_t = torch.from_numpy(X_test_np)

    input_dim = X_train_np.shape[1]
    print(f"\n=== PyTorch MLP 학습 ===")
    print(f"rows={len(all_rows)} train={len(train_rows)} test={len(test_rows)}")
    print(f"input_dim={input_dim} hidden_dim={args.hidden_dim} n_residual={args.n_residual}")

    model = EntryMLP(
        input_dim=input_dim,
        hidden_dim=args.hidden_dim,
        n_residual=args.n_residual,
        dropout=args.dropout,
    )

    # EWC: 이전 모델이 있으면 Fisher 정보 계산
    ewc = None
    if args.ewc_model and args.ewc_model.exists():
        print(f"[EWC] 이전 모델 로드: {args.ewc_model}")
        try:
            with open(args.ewc_model, "rb") as f:
                old_wrap = pickle.load(f)
            if hasattr(old_wrap, "model"):
                old_model = old_wrap.model
                old_model.to(device)
                ewc_loader = DataLoader(
                    TensorDataset(X_train_t, y_train_t, w_train_t),
                    batch_size=64, shuffle=True,
                )
                ewc = EWCRegularizer(old_model, ewc_loader, device)
                print(f"[EWC] Fisher Information Matrix 계산 완료")
        except Exception as e:
            print(f"[EWC] 로드 실패 (무시): {e}")

    t0 = time.time()
    result = _train(
        model=model,
        X_train=X_train_t, y_train=y_train_t, w_train=w_train_t,
        X_test=X_test_t, y_test_np=y_test_np,
        device=device,
        epochs=args.epochs, lr=args.lr, batch_size=args.batch_size,
        ewc=ewc, ewc_lambda=args.ewc_lambda,
        mixup_alpha=args.mixup_alpha,
    )
    print(f"학습 완료: {time.time()-t0:.1f}s  best_auc={result['best_auc']:.4f}")

    # 최종 평가
    eval_res = _evaluate(model, X_test_t, y_test_np, device)
    auc = eval_res["auc"]
    acc = eval_res["accuracy"]
    prob = eval_res["prob"]

    # net_pnl 배열 (test set)
    test_net_pnl = np.array(
        [
            (
                _to_float(f.get("__label_net_pnl_krw"))
                if _to_float(f.get("__label_net_pnl_krw")) is not None
                else (_to_float(f.get("__label_sum_exit_pnl_pct")) or 0.0)
            )
            for f, _, _ in test_rows
        ],
        dtype=np.float32,
    )

    print(f"\nauc={auc:.4f}  accuracy={acc:.4f}")
    th_res = _analyze_thresholds(prob, y_test_np, test_net_pnl, args.min_coverage_pct, args.min_threshold_count)

    # 피처 중요도 (Gradient 기반)
    model.eval()
    X_all_t = X_test_t.to(device).requires_grad_(True)
    out = model(X_all_t).mean()
    out.backward()
    grad_importance = X_all_t.grad.abs().mean(0).detach().cpu().numpy()
    feat_names = vec.get_feature_names_out()
    top_feats = sorted(zip(feat_names, grad_importance), key=lambda x: -x[1])[:15]
    print("\ntop_feature_importance (gradient-based):")
    for fname, imp in top_feats:
        print(f"  - {fname}: {imp:.6f}")

    # 모델 저장 (sklearn 호환 래퍼)
    wrapper = TorchEntryPredictor(
        model=model.cpu(),
        vectorizer=vec,
        scaler=scaler,
        device=torch.device("cpu"),
        feature_names=list(feat_names),
        recommended_threshold=float(th_res["recommended_threshold"]),
        invert_score=False,
    )
    with open(args.out_model, "wb") as f:
        pickle.dump({
            "model": wrapper,
            "vectorizer": vec,
            "scaler": scaler,
            "recommended_threshold": float(th_res["recommended_threshold"]),
            "invert_score": False,
            "model_kind": "torch_mlp",
        }, f)
    print(f"saved_model={args.out_model}")

    threshold_rows = [
        {
            "t": float(r.get("t", 0.0)),
            "n": int(r.get("n", 0)),
            "cov": float(r.get("cov", 0.0)),
            "wr": float(r.get("wr", 0.0)),
            "net": float(r.get("net", 0.0)),
        }
        for r in th_res.get("rows", [])
    ]
    recommended_row = None
    if threshold_rows:
        recommended_row = min(
            threshold_rows,
            key=lambda r: abs(float(r.get("t", 0.0)) - float(th_res["recommended_threshold"])),
        )

    # 리포트 저장
    report = {
        "model_kind": "torch_mlp",
        "auc": auc,
        "accuracy": acc,
        "recommended_threshold": float(th_res["recommended_threshold"]),
        "n_train": len(train_rows),
        "n_test": len(test_rows),
        "input_dim": input_dim,
        "hidden_dim": args.hidden_dim,
        "n_residual": args.n_residual,
        "best_auc": result["best_auc"],
        "ewc_used": ewc is not None,
        # continuous_trainer_daemon / retrain pipeline 호환 필드
        "threshold_rows": threshold_rows,
        "thresholds": [
            {
                "threshold": float(r["t"]),
                "n": int(r["n"]),
                "coverage_pct": float(r["cov"]),
                "win_rate_pct": float(r["wr"]) * 100.0,
                "net_pnl_krw_sum": float(r["net"]),
            }
            for r in threshold_rows
        ],
        "recommended": (
            {
                "threshold": float(recommended_row["t"]),
                "n": int(recommended_row["n"]),
                "coverage_pct": float(recommended_row["cov"]),
                "win_rate_pct": float(recommended_row["wr"]) * 100.0,
                "net_pnl_krw_sum": float(recommended_row["net"]),
            }
            if recommended_row is not None
            else None
        ),
    }
    with open(args.out_report, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2)
    print(f"saved_report={args.out_report}")


if __name__ == "__main__":
    main()
