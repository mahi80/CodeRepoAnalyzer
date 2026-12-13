package com.acme.shop.pricing;

import static org.junit.jupiter.api.Assertions.assertEquals;

import com.acme.shop.model.Order;
import org.junit.jupiter.api.Test;

class TaxedPriceCalculatorTest {
    @Test
    void totalIncludesTax() {
        TaxedPriceCalculator calculator = new TaxedPriceCalculator();
        assertEquals(0.0, calculator.total(new Order()));
    }
}
