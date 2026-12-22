from fastapi import FastAPI, HTTPException, Depends
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy.orm import Session
from pydantic import BaseModel
from typing import List, Optional
from datetime import datetime
from contextlib import asynccontextmanager
from app.services.scraper_service import BinanceP2PScraperService
from app.routers import scraping, auth, currency, currency_pair, binance, rates, transaction, user, commission_config, fund, notifications, whatsapp, clients, client_accounts, operations, payments, analyses, admin, bcv, bot_admin, finance
from app.core.errors import ServerErrorsAsJSON
from app.database.connection import get_db

# Modelos Pydantic
class RateResponse(BaseModel):
    id: str
    from_currency: str
    to_currency: str
    rate: float
    percentage: float
    last_updated: Optional[datetime] = None

class UserRatesResponse(BaseModel):
    user_id: str
    user_name: str
    rates: List[RateResponse]

class ConversionRequest(BaseModel):
    amount: float
    from_currency: str
    to_currency: str
    user_id: str

class ConversionResponse(BaseModel):
    original_amount: float
    converted_amount: float
    rate: float
    from_currency: str
    to_currency: str
    user: str
    percentage: float

# Estado global
app_state = {
    "last_update": datetime.now(),
    "scraper_available": False
}

# Gestión del ciclo de vida de la aplicación (nueva forma en FastAPI)
@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup
    print("🚀 Sistema iniciado correctamente")
    yield
    # Shutdown
    print("🛑 Sistema detenido")

# Crear aplicación FastAPI
app = FastAPI(
    title="Sistema de Tasas de Cambio",
    description="API para gestión de tasas de cambio P2P",
    version="1.0.0",
    lifespan=lifespan
)

# Errores no controlados -> 500 con cuerpo JSON. Se agrega ANTES que el CORS para quedar por
# dentro de él: si no, la respuesta sale sin cabeceras CORS y el panel la reporta como una
# caída de conexión en vez del error que fue.
app.add_middleware(ServerErrorsAsJSON)

# CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Trusted Host - Asegurar que los redirects usen el protocolo correcto
from starlette.middleware.trustedhost import TrustedHostMiddleware
app.add_middleware(
    TrustedHostMiddleware,
    allowed_hosts=["api.cambiosloscriollitos.com", "localhost", "127.0.0.1", "*"]
)

app.include_router(scraping.router)
app.include_router(auth.router)
app.include_router(user.router)
app.include_router(currency.router)
app.include_router(currency_pair.router)
app.include_router(binance.router)
app.include_router(rates.router)
app.include_router(transaction.router)
app.include_router(commission_config.router)
app.include_router(fund.router)
app.include_router(notifications.router)
app.include_router(whatsapp.router)
app.include_router(bcv.router)
app.include_router(clients.router)
app.include_router(client_accounts.router)
app.include_router(operations.router)
app.include_router(payments.router)
app.include_router(analyses.router)
app.include_router(admin.router)
app.include_router(bot_admin.router)
app.include_router(finance.router)

# Rutas de la API
@app.get("/")
async def root():
    return {
        "message": "🏦 Sistema de Tasas de Cambio API",
        "status": "running",
        "version": "1.0.0",
        "last_update": app_state["last_update"],
        "endpoints": {
            "docs": "/docs",
            "health": "/api/health",
            "users": "/api/users",
            "rates": "/api/rates",
            "latest_rates": "/rates/latest/{from_currency}/{to_currency}",
            "pair_rates": "/rates/pair/{pair_symbol}/latest",
            "convert": "/api/convert"
        }
    }

@app.get("/api/health")
async def health():
    return {
        "status": "healthy",
        "timestamp": datetime.now(),
        "last_update": app_state["last_update"],
        "scraper_available": app_state["scraper_available"],
    }

# REMOVED: Duplicate /rates endpoint - now handled by rates.router as public endpoint

@app.get("/api/users")
async def get_users():
    """Obtener lista de usuarios"""
    return []

@app.post("/api/convert", response_model=ConversionResponse)
async def convert_currency(request: ConversionRequest, db: Session = Depends(get_db)):
    """Calcular conversión de moneda usando tasas de base de datos con prioridad a manuales"""
    from app.repositories.exchange_rate_repository import ExchangeRateRepository
    
    repo = ExchangeRateRepository(db)
    rate_obj = repo.get_latest_rate(request.from_currency.upper(), request.to_currency.upper())
    
    if rate_obj:
        # Usar la tasa activa (ya incluye manual si está configurada)
        converted_amount = request.amount * rate_obj.rate
        
        return ConversionResponse(
            original_amount=request.amount,
            converted_amount=round(converted_amount, 2),
            rate=rate_obj.rate,
            from_currency=request.from_currency,
            to_currency=request.to_currency,
            user=request.user_id,
            percentage=rate_obj.percentage or 0
        )
    
    # Fallback al sistema anterior si no se encuentra en BD
    scraper = BinanceP2PScraperService()
    rates = await scraper.get_offers(request.user_id)
    
    # Buscar la tasa de cambio
    for rate_data in rates:
        if (rate_data["from"] == request.from_currency and 
            rate_data["to"] == request.to_currency):
            
            converted_amount = request.amount * rate_data["rate"]
            return ConversionResponse(
                original_amount=request.amount,
                converted_amount=round(converted_amount, 2),
                rate=rate_data["rate"],
                from_currency=request.from_currency,
                to_currency=request.to_currency,
                user=request.user_id,
                percentage=rate_data["percentage"]
            )
    
    # Mostrar tasas disponibles para ayudar al usuario
    available_conversions = [
        f"{rate['from']} → {rate['to']}" 
        for rate in rates
    ]
    
    raise HTTPException(
        status_code=404, 
            detail=f"Tasa de cambio no disponible. Conversiones disponibles para {request.user_id}: {available_conversions}"
    )

@app.get("/api/currencies")
async def get_currencies():
    """Obtener todas las monedas disponibles"""
    currencies = set()
    
    scraper = BinanceP2PScraperService()
    rates = await scraper.get_all_rates()
    
    for rate in rates:
        currencies.add(rate["from"])
        currencies.add(rate["to"])
    
    return {
        "currencies": sorted(list(currencies)),
        "count": len(currencies)
    }

@app.get("/api/user/{user_id}/currencies")
async def get_user_currencies(user_id: str):
    """Obtener monedas disponibles para un usuario específico"""
    scraper = BinanceP2PScraperService()
    rates = await scraper.get_offers(user_id)
    
    currencies = set()
    
    for rate in rates:
        currencies.add(rate["from"])
        currencies.add(rate["to"])
    
    return {
        "user": user_id,
        "currencies": sorted(list(currencies)),
        "count": len(currencies)
    }