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

# system credentialss
SYS_FIRST_NAME='Bank'
SYS_LAST_NAME='Islami'
SYS_EMAIL="Islami@gmail.com"
SYS_PASSWORD ="Bank1234"

SYSTEM_CLEARING_PUBLIC_ID = "00000000-0000-4000-8000-000000000001"

# db clean up
def clean_test_db():
    with SessionLocal() as db:
        db.execute(text("""
            TRUNCATE TABLE
                ledger_entries,
                refresh_tokens,
                idempotency_records,
                transactions,
                accounts,
                account_types,
                users
            RESTART IDENTITY CASCADE
        """))
        db.commit()

def create_system_clearing_account():
    with SessionLocal() as db:

        # user 
        system_user = User(
            first_name = SYS_FIRST_NAME,
            last_name=SYS_LAST_NAME,
            email=SYS_EMAIL,
            password=hashPassword(SYS_PASSWORD)
        )
        account_type = AccountType(
            name=AccountTypeName.BUSINESS,
            code=AccountTypeCode.CHECKINGS
        )
        db.add(system_user)
        db.add(account_type)
        db.flush()

        clearing_account = Account(
            user_id=system_user.id,
            public_id=SYSTEM_CLEARING_PUBLIC_ID,
            account_type_id=account_type.id,
            currency=CurrencyEnum.PKR
        )

        db.add(clearing_account)
        db.commit()


def insert_two_users():
    with SessionLocal() as db:
    # user one Insert
        print('INSERTING USERS......')
        user_a = User(
            first_name=FIRSTNAME,
            last_name=LASTNAME,
            email=EMAIL,
            password=hashPassword(TEST_PASSWORD)
            
        )
        user_b = User(
            first_name=FIRSTNAME_2,
            last_name=LASTNAME_2,
            email=EMAIL_2,
            password=hashPassword(TEST_PASSWORD_2)
            
        )

        db.add_all([user_a,user_b])
        db.flush()

        db.commit()

        return user_a.id,user_b.id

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
    response = client.post('/api/login',data={'username':email,'password':password})
    assert response.status_code == 200

    return response.json()["access_token"]



def initialize_balance():
    db=SessionLocal()

    user_a_id,user_b_id = insert_two_users()
    a_acc_id, b_acc_id = make_accounts(user_a_id, user_b_id)
    # fetch the user b's public_id for transfer 
    user_b = db.query(Account).filter(Account.id == b_acc_id).first()
    db.close() # manually closing session

    # call login and get the token
    user_a_token = login_user(client,EMAIL,TEST_PASSWORD)
    user_b_token = login_user(client,EMAIL_2,TEST_PASSWORD_2)


    # call deposit 
    response_a = client.post('/transaction/deposit',json={
              "amount":"1000.00",
              "description":"Test deposits"
                },
                headers={"Authorization":f"Bearer {user_a_token}"})
    
    response_b = client.post('/transaction/deposit',json={
                  "amount":"500.00",
                  "description":"Test deposits user 2"
                    },
                    headers={"Authorization":f"Bearer {user_b_token}"})

    #assertions
    assert response_a.status_code == 200
    assert response_b.status_code == 200

    return {
         "token_a":user_a_token,
         "token_b":user_b_token,
         "account_a":a_acc_id,
         "account_b":b_acc_id,
         "receiver_public_id":user_b.public_id
    }

def transfer_money(client,token,payload,idempotency_key):
     # fetch the public id for account id

     response = client.post('/transaction/transfer',json=payload,
        headers={"Authorization":f"Bearer {token}","Idempotency-Key":idempotency_key})

     return response

# fixture
# first check the what happens when the key is same and payload is also same
# Expected: 
#   return previous results of the previous request with same key and payload......
#   lets see if our fix and implementaion of idempotency is working ...
@pytest.fixture
def funded_accounts():
    clean_test_db() # clean up test db before any operaetions..
    create_system_clearing_account() # system clear insertions..
    return initialize_balance()


# testttt same key + samme payload.....
def test_idempotency_same_key_and_payload(funded_accounts):
    # get tokens and public id
    data = funded_accounts
    print(f"payload data: ",data)
    # token user a
    payload = {
         "reciever_public_id":data["receiver_public_id"],
         "amount":"100.00",
         "description":"test idempotency"
    }

    # send 2 same key and payload request to test..
    response_a = transfer_money(client,token=data["token_a"],payload=payload,idempotency_key="abc_123")
    response_b = transfer_money(client,token=data["token_a"],payload=payload,idempotency_key="abc_123")

    # verification
    # check both payloads are the same if same payload means pass
    payload_a = response_a.json()
    payload_b = response_b.json()
    # compare
    assert response_a.status_code == 200
    assert response_b.status_code == 200
    assert payload_a == payload_b


    with SessionLocal() as db:
        # fetch user a balance
        user_a_balance = db.execute(
            text("""
                SELECT SUM(amount)
                FROM ledger_entries
                WHERE account_id = :account_id
            """),
            {"account_id": data["account_a"]}
        ).scalar() or 0

        # user b
        user_b_balance = db.execute(
                    text("""
                        SELECT SUM(amount)
                        FROM ledger_entries
                        WHERE account_id = :account_id
                    """),
                    {"account_id": data["account_b"]}
                ).scalar() or 0

    # verification of balance 
    assert user_a_balance == Decimal("900.00")
    assert user_b_balance == Decimal("600.00")
        

# test 
def test_idempotency_same_key_diff_payload(funded_accounts):
    # get tokens and public id
    data = funded_accounts
    print(f"payload data: ",data)
    # token user a
    payload1 = {
         "reciever_public_id":data["receiver_public_id"],
         "amount":"100.00",
         "description":"test idempotency"
    }
    payload2 = {
        'reciever_public_id':data["receiver_public_id"],
        "amount":"200.00",
        "description":"test diff payload"
    }
    # send 2 same key and payload request to test..
    response_a = transfer_money(client,token=data["token_a"],payload=payload1,idempotency_key="abc_123")
    response_b = transfer_money(client,token=data["token_a"],payload=payload2,idempotency_key="abc_123")

    # verification
    # check both payloads are the same if same payload means pass
    payload_a = response_a.json()
    payload_b = response_b.json()
    # compare
    assert response_a.status_code == 200
    assert response_b.status_code == 409 # 409 for this, as system should reject this second req
    assert payload_a != payload_b


    with SessionLocal() as db:
        # fetch user a balance
        user_a_balance = db.execute(
            text("""
                SELECT SUM(amount)
                FROM ledger_entries
                WHERE account_id = :account_id
            """),
            {"account_id": data["account_a"]}
        ).scalar() or 0

        # user b
        user_b_balance = db.execute(
                    text("""
                        SELECT SUM(amount)
                        FROM ledger_entries
                        WHERE account_id = :account_id
                    """),
                    {"account_id": data["account_b"]}
                ).scalar() or 0

    # verification of balance 
    assert user_a_balance == Decimal("900.00")
    assert user_b_balance == Decimal("600.00")

def test_idempotency_diff_key_payload(funded_accounts):
    # get tokens and public id
    data = funded_accounts
    print(f"payload data: ",data)
    # token user a
    payload = {
         "reciever_public_id":data["receiver_public_id"],
         "amount":"100.00",
         "description":"test idempotency"
    }


    # changing key,, keeping payload sameee... but payload doesnt matter when we are initilaizing new trasaction.. 
    response_a = transfer_money(client,token=data["token_a"],payload=payload,idempotency_key="abc_123")
    response_b = transfer_money(client,token=data["token_a"],payload=payload,idempotency_key="abcccc_123") # changing key 

    # verification
    # check both payloads are the same if same payload means pass
    payload_a = response_a.json()
    payload_b = response_b.json()
    # compare/ ""Both trasaction should happen, as new key intializes new trasaction in our system..""
    assert response_a.status_code == 200
    assert response_b.status_code == 200 


    with SessionLocal() as db:
        # fetch user a balance
        user_a_balance = db.execute(
            text("""
                SELECT SUM(amount)
                FROM ledger_entries
                WHERE account_id = :account_id
            """),
            {"account_id": data["account_a"]}
        ).scalar() or 0

        # user b
        user_b_balance = db.execute(
                    text("""
                        SELECT SUM(amount)
                        FROM ledger_entries
                        WHERE account_id = :account_id
                    """),
                    {"account_id": data["account_b"]}
                ).scalar() or 0

    # verification of balance 
    assert user_a_balance == Decimal("800.00")
    assert user_b_balance == Decimal("700.00")

