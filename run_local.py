import conftest, uvicorn
if __name__=='__main__': uvicorn.run('tomato.main:app',env_file='.env',port=8000)
