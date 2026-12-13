def test_place_order(service):
    order = service.place_order(7, ["a", "b"])
    assert order.customer_id == 7
