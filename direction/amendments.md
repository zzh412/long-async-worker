

## Amendment (by review_model, 2026-04-13 12:44)

Add temporal credit assignment to the training pipeline — compute discounted value-to-go targets (G_t = Σ γ^{k-t} r_k) in `train.py` instead of training value head on immediate rewards. This is the standard AlphaGo Zero approach and fixes the root cause of the collapsed value predictions. Without this, the value head has ~0 useful signal for 95% of positions.
