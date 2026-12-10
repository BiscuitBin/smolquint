module counter {
  var count: int

  action init = {
    count' = 0
  }

  action step = {
    count' = count + 1
  }

  val non_negative = count >= 0

  run incrementTest = init.then(step).expect(count == 1)
}
