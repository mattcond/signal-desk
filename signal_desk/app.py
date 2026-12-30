"""Servizio HTTP chiamato da n8n. Va tenuto sulla rete Docker interna: non ha autenticazione."""

import logging

from flask import Flask, jsonify

from signal_desk import catalog, engine
from signal_desk.clock import now_ms
from signal_desk.store import Store

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s: %(message)s')
logging.getLogger('forgedge').setLevel(logging.WARNING)      # una decina di righe a ogni calcolo degli indicatori


def create_app(make_store=Store, source=engine.Source, load_catalog=catalog.load, clock=now_ms):
    app = Flask(__name__)
    app.json.ensure_ascii = False

    @app.get('/health')
    def health():
        return jsonify(status='ok')

    @app.post('/evaluate')
    def evaluate():
        return jsonify(messages=engine.evaluate(make_store(), source, load_catalog(), clock()))

    @app.post('/closing')
    def closing():
        return jsonify(messages=engine.closing(make_store(), source, clock()))

    return app
