from evals.stats import cohen_kappa, wilson


def test_wilson_stays_in_bounds_at_extremes():
    lo, hi = wilson(50, 50)
    assert hi == 1.0 and 0.92 < lo < 0.94  # 50/50 is not "100% for sure"
    lo, hi = wilson(0, 20)
    assert lo == 0.0 and 0.15 < hi < 0.17
    assert wilson(0, 0) is None


def test_wilson_matches_reference_value():
    # 46/50 = 0.92: textbook Wilson 95% interval ~ (0.8116, 0.9685)
    lo, hi = wilson(46, 50)
    assert abs(lo - 0.8116) < 0.001 and abs(hi - 0.9685) < 0.001


def test_kappa_perfect_chance_and_majority_trap():
    assert cohen_kappa([True, False, True, False], [True, False, True, False]) == 1.0
    # A judge that always says True, vs a human who says True 90% of the time: 90% agreement, kappa 0.
    human = [True] * 9 + [False]
    assert cohen_kappa(human, [True] * 10) == 0.0
    # Wikipedia's worked example: 20 both-yes, 15 both-no, 5 and 10 disagreements -> p_o 0.7, p_e 0.5, kappa 0.4
    a = [True] * 20 + [True] * 5 + [False] * 10 + [False] * 15
    b = [True] * 20 + [False] * 5 + [True] * 10 + [False] * 15
    assert cohen_kappa(a, b) == 0.4
