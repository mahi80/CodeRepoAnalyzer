def test_create_order(client):
    r = client.post("/orders", json={"customer_id": 1, "skus": ["a"]})
    assert r.status_code == 200


def test_read_order(client):
    r = client.get("/orders/1")
    assert r.status_code == 200
