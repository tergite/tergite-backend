# This code is part of Tergite
#
# (C) Chalmers Next Labs 2025
#
# This code is licensed under the Apache License, Version 2.0. You may
# obtain a copy of this license in the LICENSE.txt file in the root directory
# of this source tree or at http://www.apache.org/licenses/LICENSE-2.0.
#
# Any modifications or derivative works of this code must retain this
# copyright notice, and modified files need to carry a notice indicating
# that they have been altered from the originals.
#
"""Module containing the service methods"""

import logging
from datetime import datetime, timedelta
from typing import Any, List, Optional

import jwt
from jwt import InvalidTokenError
from sqlalchemy import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.sql._typing import (
    _ColumnExpressionArgument,
    _ColumnExpressionOrStrLabelArgument,
)
from sqlmodel import Session, delete, select, update

from utils.datetime import get_day_range, get_utc_now
from utils.exc import (
    ConflictError,
    InvalidBookingError,
    ItemNotFoundError,
    MaxBookingsError,
    NotAuthenticatedError,
)
from utils.sql_db import open_immediate_session
from utils.strings import get_random_name

from .dtos import (
    Booking,
    BookingsConfig,
    MSSTokenClaims,
    NewBookingInfo,
    NewUserInfo,
    User,
    UserProfile,
)

_Filter = _ColumnExpressionArgument[bool] | bool


def create_booking(
    db_engine: Engine,
    device_name: str,
    user_id: str,
    booking_info: NewBookingInfo,
    config: BookingsConfig,
    now: datetime,
) -> Booking:
    """Creates a new booking for the given user and returns it

    Args:
        db_engine: the SQL engine to save new job in
        device_name: the device to book
        user_id: the id of the User who is making the booking
        booking_info: the booking info
        config: the device's limits on bookings
        now: the time the booking is made at

    Returns:
        the created booking

    Raises:
        InvalidBookingError: the booking starts in the past, or its duration is out of the limits
        ConflictError: booking conflicts with another booking at {start_utc} to {end_utc}
        MaxBookingsError: you have exceeded the maximum {max_slots_per_day} bookings per day for {day_start}-{day_end}
    """
    _validate_times(booking_info, config=config, now=now)
    with open_immediate_session(db_engine) as session:
        _validate_no_overlap(session, device_name, booking_info=booking_info)
        _validate_max_slots(
            session,
            device_name,
            user_id=user_id,
            booking_info=booking_info,
            max_slots_per_day=config.max_slots_per_day,
        )

        booking = Booking(
            device_name=device_name, user_id=user_id, **booking_info.model_dump()
        )
        session.add(booking)
        session.commit()
        session.refresh(booking)
        # model validate to ensure timezone info is reloaded
        booking = Booking.model_validate(booking)
        session.expunge_all()
        return booking


def delete_bookings(db_engine: Engine, device_name: str, *filters: _Filter):
    """Deletes the device's bookings that match the given filters

    Args:
        db_engine: the SQL engine where the booking is saved
        device_name: the device whose bookings to delete
        filters: the filters that the bookings should match
    """
    with Session(db_engine) as session:
        statement = delete(Booking).where(Booking.device_name == device_name, *filters)
        session.exec(statement)
        session.commit()


def get_booking(
    db_engine: Engine, device_name: str, *filters: _Filter
) -> Optional[Booking]:
    """Retrieves the device's first booking that matches the given filters

    Args:
        db_engine: the SQL engine to query from
        device_name: the device whose booking to get
        filters: the filters that the bookings should match

    Returns:
        the booking or None if it does not exist
    """
    with Session(db_engine) as session:
        statement = select(Booking).where(Booking.device_name == device_name, *filters)
        results = session.exec(statement)
        booking = results.first()
        if booking is None:
            return None

        # model validate to ensure timezone info is reloaded
        booking = Booking.model_validate(booking)
        session.expunge_all()
        return booking


def get_many_bookings(
    db_engine: Engine,
    device_name: str,
    *filters: _Filter,
    skip: int = 0,
    limit: int | None = None,
    sort: tuple[_ColumnExpressionOrStrLabelArgument[Any]] = (),
) -> List[Booking]:
    """Retrieves the device's bookings that match the given filters

    Args:
        db_engine: the SQL engine to query from
        device_name: the device whose bookings to get
        filters: the filters that the bookings should match
        skip: number of records to ignore at the top of the returned results; default is 0
        limit: maximum number of records to return; default is None.
        sort: fields to sort by; default = (,)

    Returns:
        the list of bookings that match the given filters
    """
    with Session(db_engine) as session:
        statement = (
            select(Booking)
            .where(Booking.device_name == device_name, *filters)
            .limit(limit)
            .offset(skip)
            .order_by(*sort)
        )
        results = session.exec(statement)
        records = list(results.all())
        # model validate to ensure timezone info is reloaded
        records = [Booking.model_validate(v) for v in records]
        session.expunge_all()
        return records


def get_active_booking(db_engine: Engine, device_name: str) -> Optional[Booking]:
    """Gets the device's booking which is currently active

    Args:
        db_engine: the SQL engine to query from
        device_name: the device whose booking to get

    Returns:
        the booking or None if no active booking
    """
    with Session(db_engine) as session:
        current_timestamp = get_utc_now()
        statement = select(Booking).where(
            Booking.device_name == device_name,
            Booking.start_utc <= current_timestamp,
            Booking.end_utc >= current_timestamp,
        )
        results = session.exec(statement)
        booking = results.first()
        if booking is None:
            return None

        # model validate to ensure timezone info is reloaded
        booking = Booking.model_validate(booking)
        session.expunge_all()
        return booking


def get_next_booking(db_engine: Engine, device_name: str) -> Optional[Booking]:
    """Gets the device's next booking

    Args:
        db_engine: the SQL engine to query from
        device_name: the device whose booking to get

    Returns:
        the earliest booking that has not yet started, or None if there is none
    """
    with Session(db_engine) as session:
        current_timestamp = get_utc_now()
        statement = (
            select(Booking)
            .where(
                Booking.device_name == device_name,
                Booking.start_utc >= current_timestamp,
            )
            .order_by(Booking.start_utc)
            .limit(1)
        )
        results = session.exec(statement)
        booking = results.first()
        if booking is None:
            return None

        # model validate to ensure timezone info is reloaded
        booking = Booking.model_validate(booking)
        session.expunge_all()
        return booking


def get_or_create_user(db_engine: Engine, user_id: str) -> User:
    """Gets the user of the given id, creating one with a random name and email if none exists

    Args:
        db_engine: the SQL engine where the users are saved
        user_id: the unique identifier of the user

    Returns:
        the user
    """
    with open_immediate_session(db_engine) as session:
        user = session.exec(select(User).where(User.id == user_id)).first()
        if user is None:
            user = User(
                id=user_id,
                name=f"User-{user_id}",
                email=f"{user_id}@{get_random_name()}.com",
            )
            session.add(user)
            session.commit()
            session.refresh(user)
        session.expunge_all()
        return user


def create_user(db_engine: Engine, user_info: NewUserInfo) -> User:
    """Creates a new user and returns it

    Args:
        db_engine: the SQL engine to save new job in
        user_info: the user info

    Returns:
        the created user

    Raises:
        ConflictError: a user with the id {id} or the email {email} already exists
    """
    with Session(db_engine) as session:
        user = User(**user_info.model_dump())
        session.add(user)
        try:
            session.commit()
        except IntegrityError:
            raise ConflictError(
                f"a user with the id {user_info.id} or the email {user_info.email} already exists"
            )
        session.refresh(user)
        session.expunge_all()
        return user


def delete_user(db_engine: Engine, user_id: str) -> None:
    """Deletes the user and their bookings that have not ended, which frees the devices,
    and keeps their ended bookings without them; as the devices sharing the database share
    the user, this covers the bookings of all of them. Deleting a user already deleted
    clears what is left of them.

    Args:
        db_engine: the SQL engine where the users and bookings are saved
        user_id: the unique identifier of the user
    """
    with open_immediate_session(db_engine) as session:
        session.exec(
            delete(Booking).where(
                Booking.user_id == user_id, Booking.end_utc > get_utc_now()
            )
        )
        # SQLite applies the foreign key's ON DELETE SET NULL only under
        # PRAGMA foreign_keys = ON, which get_sql_engine leaves off
        session.exec(
            update(Booking).where(Booking.user_id == user_id).values(user_id=None)
        )
        session.exec(delete(User).where(User.id == user_id))
        session.commit()


def get_user_profile(db_engine: Engine, user_id: str) -> UserProfile:
    """Returns the user profile of the user of the given user ID

    The user profile is a subset of the user details that
    are okay to be viewed by the public

    Args:
        db_engine: the SQL engine to query from
        user_id: the unique identifier of the user

    Returns:
        the user profile of the user

    Raises:
        ItemNotFoundError: user not found
    """
    user = get_user(db_engine, User.id == user_id)
    if user is None:
        raise ItemNotFoundError("user not found")

    return UserProfile.from_user(user)


def get_user(db_engine: Engine, *filters: _Filter) -> Optional[User]:
    """Retrieves the first user that matches the given filters

    Args:
        db_engine: the SQL engine to query from
        filters: the filters that the user should match

    Returns:
        the user or None if it does not exist
    """
    with Session(db_engine) as session:
        statement = select(User).where(*filters)
        results = session.exec(statement)
        user = results.first()
        session.expunge_all()
        return user


def get_many_user_profiles(
    db_engine: Engine,
    *filters: _Filter,
    skip: int = 0,
    limit: int | None = None,
    sort: tuple[_ColumnExpressionOrStrLabelArgument[Any]] = (),
) -> List[UserProfile]:
    """Retrieves the user profiles that match the given filters

    Args:
        db_engine: the SQL engine to query from
        filters: the filters that the bookings should match
        skip: number of records to ignore at the top of the returned results; default is 0
        limit: maximum number of records to return; default is None.
        sort: fields to sort by; default = (,)

    Returns:
        the list of bookings that match the given filters
    """
    with Session(db_engine) as session:
        statement = (
            select(User).where(*filters).limit(limit).offset(skip).order_by(*sort)
        )
        results = session.exec(statement)
        records = list(results.all())
        records = [UserProfile.from_user(v) for v in records]
        session.expunge_all()
        return records


def create_mss_jwt_token(
    user: "User",
    job_id: str,
    secret_key: str,
    ttl: float,
    algorithm: str = "HS256",
    current_timestamp: Optional[datetime] = None,
    is_pulse_allowed: bool = False,
) -> str:
    """Creates a JWT token that works for jobs submitted via MSS

    Note that extra claims `exp` and `sub` get overridden
    so don't set them directly

    Args:
        user: the user for whom the token is to be created
        job_id: the unique identifier fo the job from MSS
        secret_key: the key to use to sign the token
        ttl: the time to live for the token in seconds
        algorithm: the algorithm to use to sign the JWT
        current_timestamp: the current timestamp; default = now, by the real clock that
            verifies the token, not BCC_CURRENT_DATE
        is_pulse_allowed: whether the job may be pulse-level, as MSS says of its project

    Returns:
        the JWT token
    """
    current_timestamp = current_timestamp or get_utc_now()

    exp = current_timestamp + timedelta(seconds=ttl)
    payload = dict(job=job_id, exp=exp, sub=user.id, pulse=is_pulse_allowed)
    return jwt.encode(payload, secret_key, algorithm=algorithm)


def get_mss_token_claims(
    token: str,
    secret_key: str,
    algorithm: str = "HS256",
) -> MSSTokenClaims:
    """Gets the user_id, the job_id and the pulse-level permission from the given JWT token

    Args:
        token: the JWT token of the user
        secret_key: the secret key for the JWT encoding/decoding
        algorithm: the algorithm used to encode the JWT

    Returns:
        the claims of the token; a token signed before the permission was has none

    Raises:
        NotAuthenticatedError: not authenticated
    """
    try:
        payload = jwt.decode(token, secret_key, algorithms=[algorithm])
        user_id, job_id = payload["sub"], payload["job"]
        if user_id is None:
            raise ValueError("user_id is None")

        return MSSTokenClaims(
            user_id=user_id,
            job_id=job_id,
            is_pulse_allowed=payload.get("pulse") is True,
        )
    except (InvalidTokenError, KeyError, ValueError) as exp:
        logging.error(exp)
        raise NotAuthenticatedError("not authenticated")


def _get_overlapping_bookings(
    session: Session,
    device_name: str,
    start_utc: datetime,
    end_utc: datetime,
    *filters: _Filter,
    skip: int = 0,
    limit: Optional[int] = None,
    sort: tuple[_ColumnExpressionOrStrLabelArgument[Any]] = (),
) -> List[Booking]:
    """Gets the device's bookings that overlap in given period and fulfill the extra filters if any

    Args:
        session: the SQL session to query from
        device_name: the device whose bookings to get
        start_utc: the start time of that period
        end_utc: the end time of that period
        filters: extra filters to match against
            e.g. belonging to particular user: Booking.user_id == user_id
        limit: maximum number of records to return; default is None.

    Returns:
        the list of bookings that overlap in the period
    """
    statement = (
        select(Booking)
        .where(
            Booking.device_name == device_name,
            Booking.start_utc < end_utc,
            Booking.end_utc > start_utc,
            *filters,
        )
        .limit(limit)
        .offset(skip)
        .order_by(*sort)
    )
    results = session.exec(statement)
    return list(results.all())


def _validate_no_overlap(
    session: Session, device_name: str, booking_info: NewBookingInfo
):
    """Validates that the booking_info does not overlap with another of the device's bookings

    Args:
        session: the database session for accessing the saved bookings
        device_name: the device to book
        booking_info: the booking info under examination

    Raises:
        ConflictError: booking conflicts with another booking at {start_utc} to {end_utc}
    """
    try:
        overlap_record = _get_overlapping_bookings(
            session,
            device_name,
            start_utc=booking_info.start_utc,
            end_utc=booking_info.end_utc,
            limit=1,
        )[0]
        raise ConflictError(
            f"booking conflicts with another booking at {overlap_record.start_utc} to {overlap_record.end_utc}"
        )
    except IndexError:
        pass


def _validate_max_slots(
    session: Session,
    device_name: str,
    user_id: str,
    booking_info: NewBookingInfo,
    max_slots_per_day: int,
):
    """Validates that the user's bookings of the device in the day this booking starts are
    not above the limit

    Args:
        session: the database session for accessing the saved bookings
        device_name: the device to book
        user_id: the unique identifier of the user creating the booking
        booking_info: the booking info under examination
        max_slots_per_day: the most bookings a user may hold in a day

    Raises:
        MaxBookingsError: you have exceeded the maximum {max_slots_per_day} bookings per day for {day_start}-{day_end}
    """
    day_start, day_end = get_day_range(booking_info.start_utc)
    user_bookings = _get_overlapping_bookings(
        session, device_name, day_start, day_end, Booking.user_id == user_id
    )
    if len(user_bookings) >= max_slots_per_day:
        raise MaxBookingsError(
            f"you have exceeded the maximum {max_slots_per_day} bookings per day for {day_start}-{day_end}"
        )


def _validate_times(
    booking_info: NewBookingInfo, config: BookingsConfig, now: datetime
) -> None:
    """Validates that the booking starts no earlier than a second ago and lasts within the
    device's limits

    Raises:
        InvalidBookingError: start_utc ({start_utc}) is in the past
        InvalidBookingError: duration is beyond the limit of {max_time_slot_length} seconds
        InvalidBookingError: duration is too short compared to the minimum of {min_time_slot_length} seconds
    """
    if booking_info.start_utc < now - timedelta(seconds=1):
        raise InvalidBookingError(
            f"start_utc ({booking_info.start_utc}) is in the past"
        )

    duration = booking_info.total_duration
    if duration > config.max_time_slot_length:
        raise InvalidBookingError(
            f"duration is beyond the limit of {config.max_time_slot_length} seconds"
        )
    if duration < config.min_time_slot_length:
        raise InvalidBookingError(
            f"duration is too short compared to the minimum of {config.min_time_slot_length} seconds"
        )
