import uvicorn

if __name__ == "__main__":
    uvicorn.run("researchpilot.app:create_app", host="127.0.0.1", port=8766, factory=True)
