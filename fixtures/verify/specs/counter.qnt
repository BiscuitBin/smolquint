module counter {
  var count: int

  action init = {
    count' = 0
  }

  action deadlock_init = all {
    false,
    count' = 0,
  }

  action stutter_step = {
    count' = count
  }

  action step = {
    if (count < 3) {
      count' = count + 1
    } else {
      count' = 3
    }
  }

  val non_negative = count >= 0
  val bounded_ok = count >= 0 and count <= 3
  val too_small = count < 2
  val canary_reaches_one = count < 1
  val reached_cap = count == 3
  val unreachable_ten = count == 10
}
