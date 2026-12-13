package com.acme.shop.web;

import com.acme.shop.model.Order;
import com.acme.shop.service.OrderService;
import org.springframework.web.bind.annotation.DeleteMapping;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;

@RestController
@RequestMapping("/orders")
public class OrderController {
    private final OrderService service;

    public OrderController(OrderService service) {
        this.service = service;
    }

    @PostMapping
    public Order create(@RequestBody Order order) {
        return service.placeOrder(order);
    }

    @GetMapping("/{id}")
    public Order get(@PathVariable Long id) {
        return service.find(id);
    }

    @DeleteMapping("/{id}")
    public Order cancel(@PathVariable Long id) {
        return service.cancel(id);
    }
}
