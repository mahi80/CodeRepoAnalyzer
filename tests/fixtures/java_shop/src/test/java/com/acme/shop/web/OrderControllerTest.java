package com.acme.shop.web;

import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.autoconfigure.web.servlet.WebMvcTest;
import org.springframework.test.web.servlet.MockMvc;

@WebMvcTest(OrderController.class)
class OrderControllerTest {
    @Autowired
    private MockMvc mockMvc;

    @Test
    void createReturnsOk() throws Exception {
        mockMvc.perform(post("/orders")).andExpect(status().isOk());
    }

    @Test
    void getReturnsOrder() throws Exception {
        mockMvc.perform(get("/orders/{id}", 1)).andExpect(status().isOk());
    }
}
