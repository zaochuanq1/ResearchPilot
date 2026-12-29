import uvicorn
import os
from .app import create_app

if __name__ == "__main__":
    app=create_app()
    server=uvicorn.Server(uvicorn.Config(app,host='127.0.0.1',port=int(os.getenv('RESEARCHPILOT_PORT','8766'))))
    app.state.request_shutdown=lambda:setattr(server,'should_exit',True)
    server.run()
