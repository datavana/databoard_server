import json
import os
from typing import Dict, List, Union
from datetime import datetime, timedelta, timezone
from pydantic import BaseModel, Field
import jwt
#import passlib
from jwt.exceptions import InvalidTokenError
from passlib.context import CryptContext
from fastapi import HTTPException, status

# The queue tiers a user's tasks are routed to.
TIERS = ('common', 'priority')

class Accounts:
    def __init__(self, userFile = None):

        self.pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
        self.accounts = {}

        if userFile is not None:
            self.userFile = userFile
        else:
            self.userFile = os.getenv('DATABOARD_USERFILE')

        os.makedirs(os.path.dirname(self.userFile), exist_ok=True)
        if os.path.exists(self.userFile):
            with open(self.userFile) as f:
                self.accounts = json.load(f)

    # --------- Internal-only methods ---------
    def saveUsers(self):
        """Persist current users to the JSON file."""
        with open(self.userFile, "w") as f:
            json.dump(self.accounts, f, indent=2)


    def getUser(self, username: str) -> Union["User", None]:
        """Return internal user (with password hash)."""
        user_dict = self.accounts.get(username)
        if user_dict is not None:
            return User(**user_dict)

    def authUser(self, username: str, password: str) -> Union["User", bool]:
        """Authenticate user using password hash."""
        user = self.getUser(username)
        if not user:
            return False
        if not self.pwd_context.verify(password, user.password):
           return False
        return user

    def hashPassword(self, password: str):
        return self.pwd_context.hash(password)

    def getSecretKey(self):
        return os.getenv('DATABOARD_SECRET_KEY', 'PROVIDEARANDOMSTRINGINTHEENVIRONMENT')

    def getAlgorithm(self):
        return os.getenv('DATABOARD_SECRET_ALGORITHM', 'HS256')

    def getExpires(self):
        """
        Return the token expiration time, defaults to 1 day

        :return:
        """
        return os.getenv('DATABOARD_SECRET_EXPIRES', 60 * 24)

    def getCurrentUser(self, token):
        """
        Get the current user by a JWT

        :param token:
        :return:
        """
        credException = HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )

        try:
            payload = jwt.decode(token, self.getSecretKey(), algorithms=[self.getAlgorithm()])
            username: str = payload.get("sub")
            if username is None:
                raise credException
            token_data = TokenData(username=username, version=payload.get("version"))
        except InvalidTokenError:
            raise credException

        user = self.getUser(username=token_data.username)
        if user is None:
            raise credException
        if user.tokenVersion != token_data.version:
            raise credException

        return user


    def createAccessToken(self, data: dict, expires_delta: Union[timedelta, None] = None):
        """
        Create an access token

        :param data:
        :param expires_delta:
        :return:
        """
        to_encode = data.copy()
        if expires_delta:
            expire = datetime.now(timezone.utc) + expires_delta
            to_encode.update({"exp": expire})

        encoded_jwt = jwt.encode(
            to_encode,
            self.getSecretKey(),
            algorithm=self.getAlgorithm()
        )
        return encoded_jwt

    def getAccessToken(self, form_data):
        """
        Create an access token by logging in

        :param form_data:
        :return:
        """
        user = self.authUser(form_data.username, form_data.password)
        if not user:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Incorrect username or password",
                headers={"WWW-Authenticate": "Bearer"},
            )

        access_token = self.createAccessToken(
            data={"sub": user.username, "version": user.tokenVersion},
            expires_delta= timedelta(minutes=self.getExpires()) if user.tokenExpires else None
        )
        return Token(access_token=access_token, token_type="bearer")

    # --------- Public-facing methods ---------
    def addUser(self, username: str, password: str, email: str = None,
                fullname: str = None, usertype: str = "human", tokenExpires: bool = True,
                rateLimit: Dict[str, Dict[str, int]] = None,
                scopes: List[str] = None,
                tier: str = "common") -> "PublicUser":
        if username in self.accounts:
            raise HTTPException(status_code=400, detail="User already exists")

        if usertype not in ["bot", "admin", "human"]:
            raise HTTPException(status_code=400, detail="Invalid usertype")

        if tier not in TIERS:
            raise HTTPException(status_code=400, detail="Invalid tier")

        hashed_password = self.hashPassword(password)
        self.accounts[username] = {
            "username": username,
            "email": email,
            "fullname": fullname,
            "usertype": usertype,
            "disabled": False,
            "password": hashed_password,
            "tokenVersion": 1,
            "tokenExpires": tokenExpires,
            "rateLimit": rateLimit or {},
            "scopes": scopes,
            "tier": tier
        }
        self.saveUsers()
        return PublicUser(**self.accounts[username])  # Return safe version

    def patchUser(self, username: str, *, tier: Union[str, None] = None,
                  scopes: Union[List[str], None] = None,
                  rateLimit: Union[Dict[str, Dict[str, int]], None] = None) -> "PublicUser":
        """
        Update user settings (admin).

        Only the fields that are not None are updated, so callers can change a
        single setting without touching the others.

        :param username: The user to update.
        :param tier: The queue tier, 'common' or 'priority', or None.
        :param scopes: A list of task names and 'upload', or None.
        :param rateLimit: The rate limit configuration, or None.
        :return: The updated public user.
        """
        if username not in self.accounts:
            raise HTTPException(status_code=404, detail="User not found")

        if tier is not None and tier not in TIERS:
            raise HTTPException(status_code=400, detail="Invalid tier")

        user = self.accounts[username]
        if tier is not None:
            user["tier"] = tier
        if scopes is not None:
            user["scopes"] = scopes
        if rateLimit is not None:
            user["rateLimit"] = rateLimit

        self.saveUsers()
        return PublicUser(**user)

    def disableUser(self, username: str) -> "PublicUser":
        if username not in self.accounts:
            raise HTTPException(status_code=404, detail="User not found")

        user = self.accounts[username]
        user["disabled"] = True
        user["tokenVersion"] = (user.get("tokenVersion") or 0) + 1

        self.saveUsers()
        return PublicUser(**user)  # Return safe version

    def deleteUser(self, username: str) -> dict:
        """Delete a user from the accounts."""
        if username not in self.accounts:
            raise HTTPException(status_code=404, detail="User not found")

        del self.accounts[username]
        self.saveUsers()
        return {"detail": f"User '{username}' deleted"}

class User(BaseModel):
    username: str
    email: Union[str, None] = None
    fullname: Union[str, None] = None
    usertype: Union[str, None] = None
    disabled: Union[bool, None] = None
    password: str
    tokenVersion: Union[int, None] = None
    tokenExpires: bool = True
    rateLimit: Dict[str, Dict[str, int]] = Field(default_factory=dict)
    scopes: Union[List[str], None] = None
    tier: str = 'common'

    def canAccess(self, resource: str) -> bool:
        """
        Check whether the user may access a task or the upload endpoint.

        Admins can access everything. Other users can only access the resources
        listed in their scopes; without scopes they have no access.

        :param resource: A task name or 'upload'.
        :return: True or False
        """
        if self.usertype == 'admin':
            return True
        return resource in (self.scopes or [])


class PublicUser(BaseModel):
    username: str
    email: Union[str, None] = None
    fullname: Union[str, None] = None
    usertype: Union[str, None] = None
    disabled: Union[bool, None] = None
    tokenVersion: Union[int, None] = None
    tokenExpires: bool = True
    rateLimit: Dict[str, Dict[str, int]] = Field(default_factory=dict)
    scopes: Union[List[str], None] = None
    tier: str = 'common'

class Token(BaseModel):
    access_token: str
    token_type: str

class TokenData(BaseModel):
    username: Union[str, None] = None,
    version: Union[int, None] = None
