"""Servizio HTTP chiamato da n8n. Va tenuto sulla rete Docker interna: non ha autenticazione."""

import logging

from flask import Flask, jsonify, request

from signal_desk import catalog, engine
from signal_desk.clock import now_ms
from signal_desk.store import Store

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s: %(message)s')


def create_app(make_store=Store, source=engine.Source, load_catalog=catalog.load, clock=now_ms):
    app = Flask(__name__)
    app.json.ensure_ascii = False

    @app.get('/health')
    def health():
        return jsonify(status='ok')

    @app.post('/evaluate')
    def evaluate():
        return jsonify(messages=engine.evaluate(make_store(), source, load_catalog(), clock()))

    @app.post('/action')
    def action():
        body = request.get_json(silent=True) or {}
        position_id, _, name = str(body.get('data', '')).partition(':')
        if not position_id.isdigit():
            return jsonify(error='data non valido'), 400
        try:
            return jsonify(engine.act(make_store(), source, int(position_id), name, clock()))
        except ValueError as e:
            return jsonify(error=str(e)), 400

    return app
