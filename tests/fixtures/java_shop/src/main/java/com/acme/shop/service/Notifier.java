package com.acme.shop.service;

import com.acme.shop.model.Order;
import org.springframework.stereotype.Component;
import org.springframework.web.client.RestTemplate;

@Component
public class Notifier {
    private final RestTemplate rest = new RestTemplate();

    public void sendReceipt(Order order, double total) {
        rest.postForObject("https://mail.example.com/send", order, String.class);
    }
}
