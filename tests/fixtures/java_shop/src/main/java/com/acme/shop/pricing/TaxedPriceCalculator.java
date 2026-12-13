package com.acme.shop.pricing;

import com.acme.shop.model.Order;
import com.acme.shop.model.OrderLine;
import org.springframework.stereotype.Component;

@Component
public class TaxedPriceCalculator implements PriceCalculator {
    static final double TAX_RATE = 0.2;

    @Override
    public double total(Order order) {
        double subtotal = 0;
        for (OrderLine line : order.getLines()) {
            subtotal += lineTotal(line);
        }
        return applyTax(subtotal);
    }

    double lineTotal(OrderLine line) {
        return line.qty() * line.unitPrice();
    }

    private double applyTax(double amount) {
        return amount * (1 + TAX_RATE);
    }
}
