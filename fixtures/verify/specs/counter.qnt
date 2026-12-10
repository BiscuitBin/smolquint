module counter {
  var count: int

  action init = {
    count' = 0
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
}
