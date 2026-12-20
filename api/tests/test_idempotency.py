"""/
AN Integration test to ensure the idempotent trasactions are working idempotently
"""

from api.main import app
from api.database import SessionLocal
from api.models import User, Account, AccountType, AccountTypeCode, AccountTypeName, LedgerEntries
from api.auths.auths_utitlies import hashPassword
import pytest
from fastapi.testclient import TestClient
from fastapi import HTTPException,Header,Response,Request
from sqlalchemy import text
from api.schema.schema import CurrencyEnum
from api.router.transactions import deposit_money
from decimal import Decimal




# User 1
FIRSTNAME="Ali"
LASTNAME="Khan"
EMAIL="ali@gmail.com"
TEST_PASSWORD="abc123"
# user 2
FIRSTNAME_2="Islamic"
LASTNAME_2="Bank"
EMAIL_2="bank@gmail.com"
TEST_PASSWORD_2="abc1233"


def insert_two_users():
    with SessionLocal() as db:
    # user one Insert
        print('INSERTING USERS......')
        user_a = User(
            first_name=FIRSTNAME,
            last_name=LASTNAME,
            email=EMAIL,
            pasword=hashPassword(TEST_PASSWORD)
            
        )
        user_b = User(
            first_name=FIRSTNAME_2,
            last_name=LASTNAME_2,
            email=EMAIL_2,
            pasword=hashPassword(TEST_PASSWORD_2)
            
        )

        db.add_all([user_a,user_b])
        user_a_id = user_a.id
        user_b_id = user_b.id
        db.commit()

        return user_a,user_a

def make_accounts(id_1,id_2):
    # seach this id in db 
    
        with SessionLocal() as db:
            user_a = db.query(User).filter(User.id == id_1).first()
            user_b = db.query(User).filter(User.id == id_2).first()

            if not user_a or not user_b:
                return {'message':'user not found'}

            # create accounts
            user_a_acctype = AccountType(
                name=AccountTypeName.BUSINESS,
                code=AccountTypeCode.CHECKINGS
            )
            user_b_acctype = AccountType(
                name=AccountTypeName.BUSINESS,
                code=AccountTypeCode.CHECKINGS
                        )

            db.add_all([user_a_acctype,user_b_acctype])
            db.flush()


            # now account
            user_a_acc = Account(
                user_id = user_a.id,
                account_type_id=user_a_acctype.id,
                currency=CurrencyEnum.PKR
            )
            user_b_acc = Account(
                user_id = user_b.id,
                account_type_id=user_b_acctype.id,
                currency=CurrencyEnum.PKR
            )

            db.add_all([user_a_acc,user_b_acc])
            db.commit()

            return user_a_acc.id,user_b_acc.id


# fastapi client
client = TestClient(app)

# LOGIN
def login_user(client,email,password):
    response = client.post('/login',data={'username':email,'password':password})
    assert response.status_code == 200

    return response.json()["access_token"]


def initialize_balance():
    user_a,user_b = insert_two_users()

    # call login and get the token
    user_a_token = login_user(client,EMAIL,TEST_PASSWORD)

    a_acc_id,b_acc_id = make_accounts(user_a.id,user_b.id) # returns the accounts ids

    # call deposit 
    response = client.post('/transaction/deposit',json={
              "amount":"1000.00",
              "decsription":"Test deposits"
                },
                headers={"Authorization":f"Bearer {user_a_token}"})

    #assertions
    print(f'Response from deposit endpoint....is JSON :{response.json()}')
    assert response.status_code == 200



# fixture
# first check the what happens when the key is same and payload is also same
# Expected: 
#   return previous results of the previous request with same key and payload......
#   lets see if our fix and implementaion of idempotency is working ...

@pytest.fixture
def test_idempotency_samekey_samepayload():
    pass
    















############## integrations TESTSSSSSSSS ######################



def _login():
    with TestClient(app) as client:
        res = client.post('/login',data={'username':EMAIL,'password':TEST_PASSWORD})
