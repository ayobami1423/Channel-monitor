import random

PREDICTION_MODE = (
    os.environ.get("PREDICTION_MODE", "weighted").strip().lower()
)  # "weighted" or "top"


def predict_next_outcome(chat_id: int) -> tuple[str, dict[str, float], int]:
  local_seq = list(channel_history[chat_id])
  last_outcome = local_seq[-1]

  local_probs = compute_transition_probs(local_seq, last_outcome)

  # Global transition pool across all 10 source channels
  global_weighted: Counter[str] = Counter()
  total_global_samples = 0
  for cid, hist in channel_history.items():
    seq = list(hist)
    if len(seq) < 2:
      continue
    g_probs = compute_transition_probs(seq, last_outcome)
    weight = len(seq)
    for label in OUTCOME_LABELS:
      global_weighted[label] += g_probs[label] * weight
    total_global_samples += weight

  raw_scores: dict[str, float] = {}
  for label in OUTCOME_LABELS:
    p_local = local_probs[label]
    if total_global_samples > 0:
      p_global = global_weighted[label] / total_global_samples
      combined = 0.75 * p_local + 0.25 * p_global
    else:
      combined = p_local
    raw_scores[label] = combined

  total_score = sum(raw_scores.values()) or 1.0
  normalized = {
      label: round((raw_scores[label] / total_score) * 100, 1)
      for label in OUTCOME_LABELS
  }

  if PREDICTION_MODE == "top":
    picked_label = max(normalized, key=lambda k: normalized[k])
  else:
    weights = [max(raw_scores[label], 0.0) for label in OUTCOME_LABELS]
    picked_label = random.choices(OUTCOME_LABELS, weights=weights, k=1)[0]

  return picked_label, normalized, len(local_seq)
