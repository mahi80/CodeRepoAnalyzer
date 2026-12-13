package com.acme.shop.model;

public record OrderLine(String sku, int qty, double unitPrice) {
}
