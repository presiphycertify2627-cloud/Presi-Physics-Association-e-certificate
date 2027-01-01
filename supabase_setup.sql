-- Run once in Supabase SQL Editor.
-- Adds a flag that lets the admin publish exactly one event on /register.
ALTER TABLE public.events
ADD COLUMN IF NOT EXISTS registration_visible boolean NOT NULL DEFAULT false;

-- Close public registration initially. Existing events, registrations and certificates remain unchanged.
UPDATE public.events SET registration_visible = false;
