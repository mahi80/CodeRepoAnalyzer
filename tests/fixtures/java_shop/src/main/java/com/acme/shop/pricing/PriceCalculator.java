package com.acme.shop.pricing;

import com.acme.shop.model.Order;

public interface PriceCalculator {
    double total(Order order);
}
