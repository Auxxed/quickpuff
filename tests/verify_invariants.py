"""Formal Z3 invariant proofs for quickpuff."""
import sys

sys.dont_write_bytecode = True

from z3 import And, BitVec, BitVecVal, If, Int, Or, Real, RealVal, Solver, ZeroExt, unsat


def prove(name, solver):
    res = solver.check()
    if res != unsat:
        raise AssertionError(f"FAILED {name}: {res} model={solver.model()}")
    print(f"PROVED unsat: {name}")


def prove_ramp_safety_envelope():
    s = Solver()
    MIN_T, MAX_T, MAX_BOOST = RealVal(400), RealVal(620), RealVal(36)
    base_f = Real("base_f")
    offset = Real("offset")
    at = Real("at")
    nxt = Real("nxt")
    s.add(base_f >= MIN_T, base_f <= MAX_T)
    s.add(offset >= RealVal(-150), offset <= RealVal(150))
    # Clamp target to [MIN_T, MAX_T]
    raw_t = base_f + offset
    t_live = If(raw_t < MIN_T, MIN_T, If(raw_t > MAX_T, MAX_T, raw_t))
    # Boost mode further caps at base_f + MAX_BOOST and requires > base_f + 0.5
    t_boost = If(t_live > base_f + MAX_BOOST, base_f + MAX_BOOST, t_live)
    boost_f = t_boost - base_f
    dur_raw = nxt - at
    boost_s = If(dur_raw < RealVal(1), RealVal(1), If(dur_raw > RealVal(60), RealVal(60), dur_raw))
    s.add(Or(
        t_live < MIN_T,
        t_live > MAX_T,
        And(t_boost > base_f + RealVal("0.5"), Or(
            t_boost < MIN_T,
            t_boost > MAX_T,
            boost_f <= RealVal("0.5"),
            boost_f > MAX_BOOST,
            boost_s < RealVal(1),
            boost_s > RealVal(60),
        )),
    ))
    prove("ramps.plan heater temperature & boost safety envelope", s)


def prove_battery_health_bounds():
    s = Solver()
    mah = Int("mah")
    rated = Int("rated")
    s.add(mah >= 100, mah <= 20000, rated >= 500, rated <= 10000)
    # Nearest integer of mah * 100 / rated: q = floor((200*mah + rated) / (2*rated))
    q, r = Int("q"), Int("r")
    s.add(200 * mah + rated == q * (2 * rated) + r, r >= 0, r < 2 * rated)
    health = If(q > 100, 100, q)
    s.add(Or(health < 1, health > 100))
    prove("history.battery_capacity_fields health percentage in [1, 100]", s)


def prove_ulid_bit_bijection():
    s = Solver()
    n = BitVec("n", 128)
    # Encode into 26 5-bit digits (shifts 125, 120, ..., 0) and reconstruct
    acc = BitVecVal(0, 130)
    n130 = ZeroExt(2, n)
    for shift in range(125, -1, -5):
        digit = (n130 >> BitVecVal(shift, 130)) & BitVecVal(31, 130)
        acc = (acc << BitVecVal(5, 130)) | digit
    reconstructed = acc & BitVecVal((1 << 128) - 1, 130)
    s.add(reconstructed != n130)
    prove("codec 128-bit ULID <-> 26x5-bit Crockford Base32 bijection", s)


def prove_revision_base21_step():
    s = Solver()
    n, q, r = Int("n"), Int("q"), Int("r")
    s.add(n >= 1, n - 1 == 21 * q + r, r >= 0, r < 21)
    # Reconstructing value from quotient q and digit (r + 1) recovers n, and q < n guarantees termination.
    s.add(Or(q * 21 + (r + 1) != n, q < 0, q >= n))
    prove("utils.PuffcoUtils bijective base-21 revision encoding invertibility & termination", s)


def prove_audit_place_monotonicity():
    s = Solver()
    EPOCH = Int("EPOCH")
    s.add(EPOCH == 1_000_000_000)
    t1, t2, dev_clk = Int("t1"), Int("t2"), Int("dev_clk")
    host_now = Real("host_now")
    s.add(dev_clk >= 0, dev_clk < EPOCH)
    s.add(t1 >= 0, t2 >= 0, t1 <= t2, t2 <= dev_clk)
    p1 = host_now - (dev_clk - t1)
    p2 = host_now - (dev_clk - t2)
    s.add(Or(p1 > host_now, p2 > host_now, p1 > p2))
    prove("audit.place boot-relative timestamps <= host_now and order-preserving", s)


if __name__ == "__main__":
    prove_ramp_safety_envelope()
    prove_battery_health_bounds()
    prove_ulid_bit_bijection()
    prove_revision_base21_step()
    prove_audit_place_monotonicity()
    print("ALL Z3 PROOFS VERIFIED UNSAT")
