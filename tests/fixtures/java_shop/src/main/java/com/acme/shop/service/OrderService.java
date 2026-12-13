package com.acme.shop.service;

import com.acme.shop.model.Order;
import com.acme.shop.pricing.PriceCalculator;
import com.acme.shop.repo.OrderRepository;
import java.util.List;
import org.springframework.stereotype.Service;

@Service
public class OrderService {
    private final OrderRepository orders;
    private final PriceCalculator calculator;
    private final Notifier notifier;

    public OrderService(OrderRepository orders, PriceCalculator calculator, Notifier notifier) {
        this.orders = orders;
        this.calculator = calculator;
        this.notifier = notifier;
    }

    /** Price, store and confirm an order. */
    public Order placeOrder(Order order) {
        double total = calculator.total(order);
        Order saved = orders.save(order);
        notifier.sendReceipt(saved, total);
        return saved;
    }

    public Order cancel(Long id) {
        var order = orders.findById(id).orElseThrow();
        order.setStatus("cancelled");
        return orders.save(order);
    }

    public Order find(Long id) {
        return orders.findById(id).orElseThrow();
    }

    public List<Order> openOrders() {
        return orders.findByStatus("new");
    }
}
