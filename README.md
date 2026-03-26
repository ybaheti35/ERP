# SATYAM ERP

A lightweight ERP system for small and medium manufacturing businesses.

## Features

* Purchase Order parsing and tracking
* Invoice ingestion and processing
* Inventory Management System (IMS)
* Grade-wise stock tracking
* Palletization and warehouse logic

## Tech Stack

* Backend: Python
* Frontend: HTML
* Database: SQLite (local)

## Structure

* `api_server.py` → backend server
* `po_*` → purchase order logic
* `invoice_*` → invoice processing
* `ims-*` → inventory management UI

## How to Run

1. Install dependencies
2. Run:
   python api_server.py
3. Open:
   http://localhost:8080

## Notes

* This repo contains only code
* No sensitive business data is stored
