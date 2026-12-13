package com.acme.shop.model;

import jakarta.persistence.Entity;
import jakarta.persistence.Id;
import java.util.ArrayList;
import java.util.List;

/** A customer order. */
@Entity
public class Order {
    @Id
    private Long id;
    private String status = "new";
    private List<OrderLine> lines = new ArrayList<>();

    public Long getId() {
        return id;
    }

    public List<OrderLine> getLines() {
        return lines;
    }
}
